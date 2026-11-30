"""ModelClient on Anthropic's Messages API, with a faked SDK client (no network)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import MagicMock

import pytest

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")

from rho_agent.client import pricing
from rho_agent.client.anthropic_messages import (
    effort_for,
    is_anthropic_items,
    strip_thinking,
    thinking_style,
    to_anthropic_effort,
    to_anthropic_format,
    to_anthropic_messages,
    to_anthropic_tool_choice,
    to_anthropic_tools,
    usage_of,
)
from rho_agent.client.model import (
    DEFAULT_ANTHROPIC_MODEL,
    Message,
    ModelCallError,
    ModelClient,
    Prompt,
    StreamEvent,
    default_model,
    to_response_input,
)
from rho_agent.core.agent import Agent
from rho_agent.core.config import AgentConfig
from rho_agent.core.models import limits_for
from rho_agent.core.session import Session
from rho_agent.core.state import State
from rho_agent.tools.base import ToolHandler, ToolInvocation, ToolOutput
from rho_agent.tools.registry import ToolRegistry

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "RHO_AGENT_BASE_URL",
        "RHO_AGENT_API_KEY",
        "RHO_AGENT_MODEL",
        "RHO_AGENT_API",
        "RHO_AGENT_PRICE_INPUT",
        "RHO_AGENT_PRICE_CACHED_INPUT",
        "RHO_AGENT_PRICE_CACHE_WRITE",
        "RHO_AGENT_PRICE_OUTPUT",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# Fakes for the SDK's message objects and streams
# ---------------------------------------------------------------------------


def _usage(uncached: int = 10, read: int = 0, written: int = 0, out: int = 40, thinking: int = 0):
    return NS(
        input_tokens=uncached,
        cache_read_input_tokens=read,
        cache_creation_input_tokens=written,
        output_tokens=out,
        output_tokens_details=NS(thinking_tokens=thinking),
    )


def _thinking(signature: str = "SIG1", text: str = "") -> NS:
    return NS(type="thinking", thinking=text, signature=signature)


def _text(text: str) -> NS:
    return NS(type="text", text=text)


def _tool_use(call_id: str, name: str, arguments: dict[str, Any]) -> NS:
    return NS(type="tool_use", id=call_id, name=name, input=arguments)


def _message(*content: NS, stop_reason: str = "end_turn", usage: Any = None, **kw: Any) -> NS:
    return NS(
        content=list(content),
        stop_reason=stop_reason,
        stop_details=kw.get("stop_details"),
        usage=usage or _usage(),
        fail=kw.get("fail"),
    )


def _bad_request(text: str) -> Exception:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(400, request=request)
    return anthropic.BadRequestError(text, response=response, body=None)


def _server_error(text: str = "overloaded") -> Exception:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(529, request=request)
    return anthropic.APIStatusError(text, response=response, body=None)


def _events_for(message: NS) -> list[NS]:
    """Stream events the SDK helper yields for ``message``: block starts and text deltas."""
    events = []
    for block in message.content:
        events.append(NS(type="content_block_start", content_block=block))
        if block.type == "text":
            events.append(NS(type="text", text=block.text))
    return events


class _Stream:
    def __init__(self, message: NS) -> None:
        self._message = message

    async def __aenter__(self) -> _Stream:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    def __aiter__(self):
        async def gen():
            for event in _events_for(self._message):
                yield event
            # A connection lost after output has started.
            if getattr(self._message, "fail", None) is not None:
                raise self._message.fail

        return gen()

    async def get_final_message(self) -> NS:
        return self._message


class _FakeMessages:
    """Replays scripted results; an exception in the script is raised on that request."""

    def __init__(self, *script: NS | Exception) -> None:
        self._script = list(script)
        self.requests: list[dict[str, Any]] = []

    def _next(self, kwargs: dict[str, Any]) -> NS:
        # Copy the messages: the client may rewrite them for a retry.
        self.requests.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def stream(self, **kwargs: Any) -> Any:
        fake = self

        class _Manager:
            async def __aenter__(self) -> _Stream:
                return _Stream(fake._next(kwargs))

            async def __aexit__(self, *exc: Any) -> None:
                return None

        return _Manager()

    async def create(self, **kwargs: Any) -> NS:
        return self._next(kwargs)


def _client(
    *script: NS | Exception, model: str = "claude-opus-5-5", **kwargs: Any
) -> tuple[ModelClient, _FakeMessages]:
    client = ModelClient(model=model, api_key="test-key", api="anthropic", **kwargs)
    messages = _FakeMessages(*script)
    client._anthropic._client = NS(messages=messages)
    return client, messages


async def _collect(client: ModelClient, prompt: Prompt) -> list[StreamEvent]:
    return [event async for event in client.stream(prompt)]


def _prompt(text: str = "hi", **kwargs: Any) -> Prompt:
    return Prompt(system="sys", messages=[Message(role="user", content=text)], **kwargs)


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------


def test_tool_results_and_attached_images_share_one_user_message() -> None:
    history = [
        Message(role="user", content="read both"),
        Message(
            role="assistant",
            content="Reading.",
            tool_calls=[
                {"id": "call_1", "function": {"name": "read", "arguments": '{"path": "a"}'}},
                {"id": "call.2", "function": {"name": "read", "arguments": '{"path": "b"}'}},
            ],
        ),
        Message(role="tool", tool_call_id="call_1", content="A"),
        Message(role="tool", tool_call_id="call.2", content=""),
        Message(
            role="user",
            content=[
                {"type": "text", "text": "Images"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
            ],
        ),
    ]

    assert to_anthropic_messages(history) == [
        {"role": "user", "content": [{"type": "text", "text": "read both"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Reading."},
                {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "a"}},
                # IDs are made safe for Anthropic's pattern, on both sides.
                {"type": "tool_use", "id": "call_2", "name": "read", "input": {"path": "b"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "A"},
                {"type": "tool_result", "tool_use_id": "call_2"},
                {"type": "text", "text": "Images"},
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
                },
            ],
        },
    ]


def test_thinking_replays_in_order_and_stale_blocks_are_left_out() -> None:
    message = Message(
        role="assistant",
        content=None,
        tool_calls=[{"id": "toolu_1", "function": {"name": "read", "arguments": "{}"}}],
        response_items=[
            {"type": "thinking", "thinking": "", "signature": "SIG1"},
            {"type": "redacted_thinking", "data": "RED"},
            {"type": "text", "text": "Let me look."},
            {"type": "tool_use", "id": "toolu_1"},
        ],
    )

    [replayed] = to_anthropic_messages([message])
    assert replayed["content"] == [
        {"type": "thinking", "thinking": "", "signature": "SIG1"},
        {"type": "redacted_thinking", "data": "RED"},
        {"type": "text", "text": "Let me look."},
        {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {}},
    ]

    [without] = to_anthropic_messages([message], stale={"SIG1", "RED"})
    assert [b["type"] for b in without["content"]] == ["text", "tool_use"]


def test_items_from_the_other_backend_are_not_replayed() -> None:
    reasoning = [{"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "E"}]
    responses_message = Message(role="assistant", content="Done.", response_items=reasoning)
    assert to_anthropic_messages([responses_message]) == [
        {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}
    ]

    thinking = [
        {"type": "thinking", "thinking": "", "signature": "SIG"},
        {"type": "text", "text": "Done."},
    ]
    anthropic_message = Message(role="assistant", content="Done.", response_items=thinking)
    assert to_response_input([anthropic_message]) == [{"role": "assistant", "content": "Done."}]


def test_tools_tool_choice_effort_and_format_convert() -> None:
    assert to_anthropic_tools(TOOLS) == [
        {
            "name": "read",
            "description": "Read a file",
            "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
        }
    ]
    assert to_anthropic_tool_choice("none") == {"type": "none"}
    # Current models reject forced tool use.
    assert to_anthropic_tool_choice("required") == {"type": "auto"}
    assert to_anthropic_tool_choice({"type": "function", "function": {"name": "x"}}) == {
        "type": "auto"
    }
    assert to_anthropic_tool_choice(None) is None
    assert to_anthropic_effort("minimal") == "low"
    assert to_anthropic_effort("xhigh") == "xhigh"
    with pytest.raises(ValueError):
        to_anthropic_effort("extreme")
    schema = {"type": "object", "properties": {}}
    assert to_anthropic_format(
        {"type": "json_schema", "json_schema": {"name": "out", "schema": schema}}
    ) == {"type": "json_schema", "schema": schema}


def test_usage_counts_cached_input_in_the_prompt_size() -> None:
    usage = usage_of(_usage(uncached=50, read=900, written=50, out=20, thinking=5))
    assert usage == {
        "input_tokens": 1000,
        "output_tokens": 20,
        "cached_tokens": 900,
        "cache_write_tokens": 50,
        "reasoning_tokens": 5,
    }


def test_strip_thinking_keeps_responses_reasoning() -> None:
    reasoning = [{"type": "reasoning", "id": "rs", "summary": [], "encrypted_content": "E"}]
    messages = [
        {"role": "assistant", "content": "a", "response_items": reasoning},
        {
            "role": "assistant",
            "content": "b",
            "response_items": [
                {"type": "thinking", "thinking": "", "signature": "S"},
                {"type": "text", "text": "b"},
            ],
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "t"}],
            "response_items": [
                {"type": "thinking", "thinking": "", "signature": "S2"},
                {"type": "tool_use", "id": "t"},
            ],
        },
    ]
    stripped = strip_thinking(messages)
    assert stripped[0] == messages[0]
    assert stripped[1]["response_items"] == [{"type": "text", "text": "b"}]
    assert "response_items" not in stripped[2]
    assert not is_anthropic_items(None)


# ---------------------------------------------------------------------------
# Requests and streams
# ---------------------------------------------------------------------------


async def test_request_carries_caching_thinking_and_effort() -> None:
    client, fake = _client(_message(_text("ok")), reasoning_effort="high", temperature=0.2)

    await _collect(client, _prompt(tools=TOOLS, tool_choice="none"))

    request = fake.requests[0]
    assert request["model"] == "claude-opus-5-5"
    assert request["system"] == "sys"
    assert request["cache_control"] == {"type": "ephemeral"}
    assert request["thinking"] == {"type": "adaptive"}
    assert request["output_config"] == {"effort": "high"}
    assert request["tool_choice"] == {"type": "none"}
    assert request["max_tokens"] == 64_000
    assert "temperature" not in request
    assert client.api == "anthropic"


async def test_stream_yields_text_tool_calls_and_stores_thinking() -> None:
    final = _message(
        _thinking("SIG1"),
        _text("First."),
        _text("Second."),
        _tool_use("toolu_1", "read", {"path": "a.txt"}),
        stop_reason="tool_use",
        usage=_usage(uncached=10, read=80, written=10, out=30, thinking=12),
    )
    client, _ = _client(final)

    events = await _collect(client, _prompt())

    assert [e.content for e in events if e.type == "text"] == ["First.", "\n\n", "Second."]
    [call] = [e.tool_call for e in events if e.type == "tool_call"]
    assert (call.id, call.name, call.arguments, call.parse_error) == (
        "toolu_1",
        "read",
        {"path": "a.txt"},
        None,
    )
    done = events[-1]
    assert done.type == "done" and done.stop_reason == "tool_use"
    assert done.usage["input_tokens"] == 100
    assert done.usage["cached_tokens"] == 80
    assert done.usage["reasoning_tokens"] == 12
    assert done.response_items == [
        {"type": "thinking", "thinking": "", "signature": "SIG1"},
        {"type": "text", "text": "First."},
        {"type": "text", "text": "Second."},
        {"type": "tool_use", "id": "toolu_1"},
    ]


async def test_response_without_thinking_stores_no_items() -> None:
    client, _ = _client(_message(_text("ok")))
    events = await _collect(client, _prompt())
    assert events[-1].response_items is None


async def test_truncated_tool_call_is_not_run() -> None:
    client, _ = _client(
        _message(_tool_use("toolu_1", "read", {}), stop_reason="max_tokens"),
    )
    events = await _collect(client, _prompt())
    [call] = [e.tool_call for e in events if e.type == "tool_call"]
    assert call.parse_error and "max_tokens" in call.parse_error


async def test_refusal_is_a_policy_refusal() -> None:
    client, _ = _client(
        _message(
            stop_reason="refusal",
            stop_details=NS(category="cyber", explanation="Declined."),
        )
    )
    events = await _collect(client, _prompt())
    assert events[-1].type == "error"
    assert events[-1].error_kind == "policy_refusal"
    assert "cyber" in events[-1].content


async def test_http_errors_become_error_events() -> None:
    client, _ = _client(_bad_request("prompt is too long: 1200000 tokens > 1000000 maximum"))
    events = await _collect(client, _prompt())
    assert events == [events[0]]
    assert events[0].type == "error" and events[0].error_kind == "context_overflow"


async def test_rejected_thinking_is_dropped_and_never_sent_again() -> None:
    history = [
        Message(role="user", content="go"),
        Message(
            role="assistant",
            content="Earlier.",
            response_items=[
                {"type": "thinking", "thinking": "", "signature": "OLD"},
                {"type": "text", "text": "Earlier."},
            ],
        ),
        Message(role="user", content="next"),
    ]
    rejection = _bad_request(
        "messages.1.content.0: Invalid `signature` in `thinking` block. "
        "The block is bound to a different conversation."
    )
    client, fake = _client(rejection, _message(_text("ok")), _message(_text("ok")))
    prompt = Prompt(system="sys", messages=history)

    events = await _collect(client, prompt)
    assert events[-1].type == "done"
    assert fake.requests[0]["messages"][1]["content"][0]["type"] == "thinking"
    assert fake.requests[1]["messages"][1]["content"] == [{"type": "text", "text": "Earlier."}]

    # The rejected block stays out of later requests without another failure.
    await _collect(client, prompt)
    assert len(fake.requests) == 3
    assert fake.requests[2]["messages"][1]["content"] == [{"type": "text", "text": "Earlier."}]


async def test_models_without_adaptive_thinking_get_none() -> None:
    rejection = _bad_request("thinking.type: 'adaptive' is not supported on this model")
    client, fake = _client(rejection, _message(_text("ok")), _message(_text("ok")))

    await _collect(client, _prompt())
    await _collect(client, _prompt())

    assert "thinking" in fake.requests[0]
    assert "thinking" not in fake.requests[1]
    assert "thinking" not in fake.requests[2]


async def test_non_streaming_mode_yields_the_same_events() -> None:
    client, fake = _client(_message(_text("ok"), _tool_use("t1", "read", {})), streaming=False)
    events = await _collect(client, _prompt())
    assert [e.type for e in events] == ["text", "tool_call", "done"]
    assert fake.requests[0]["max_tokens"] == 16_000


async def test_complete_prompt_and_complete() -> None:
    client, fake = _client(
        _message(_text("summary")),
        _message(stop_reason="refusal"),
        _message(_text("review")),
    )

    text, usage = await client.complete_prompt(_prompt(tools=TOOLS, tool_choice="none"))
    assert text == "summary" and usage["input_tokens"] == 10

    with pytest.raises(ModelCallError) as failure:
        await client.complete_prompt(_prompt())
    assert failure.value.kind == "policy_refusal"

    text, _ = await client.complete(
        [{"role": "system", "content": "be brief"}, {"role": "user", "content": "review"}]
    )
    assert text == "review"
    assert fake.requests[2]["system"] == "be brief"
    assert fake.requests[2]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "review"}]}
    ]


# ---------------------------------------------------------------------------
# Choosing the backend, pricing, limits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("base_url", "api", "expected"),
    [
        (None, "anthropic", "anthropic"),
        ("https://api.anthropic.com", None, "anthropic"),
        ("https://gateway.example.com", "anthropic", "anthropic"),
        ("https://openrouter.ai/api/v1", None, "responses"),
    ],
)
def test_endpoint_choice(base_url: str | None, api: str | None, expected: str) -> None:
    client = ModelClient(model="m", base_url=base_url, api_key="k", api=api)
    assert client.api == expected


def test_anthropic_variables_are_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-be-used")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://wrong.example.com")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "anthropic-beta: injected-2026")
    monkeypatch.setenv("RHO_AGENT_API_KEY", "rho-key")
    client = ModelClient(model="m", api="anthropic")
    sdk = client._anthropic.sdk_client
    assert sdk.api_key == "rho-key"
    assert str(sdk.base_url).rstrip("/") == "https://api.anthropic.com"
    assert "anthropic-beta" not in sdk.default_headers
    # Hidden only while the client is built, then put back for other tools.
    assert os.environ["ANTHROPIC_CUSTOM_HEADERS"] == "anthropic-beta: injected-2026"


def test_default_model_follows_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    assert default_model() != DEFAULT_ANTHROPIC_MODEL
    monkeypatch.setenv("RHO_AGENT_API", "anthropic")
    assert default_model() == DEFAULT_ANTHROPIC_MODEL
    monkeypatch.setenv("RHO_AGENT_MODEL", "claude-sonnet-5-5")
    assert default_model() == "claude-sonnet-5-5"


def test_claude_prices_include_cache_writes() -> None:
    prices = pricing.table_prices("claude-opus-5-5")
    assert prices is not None
    assert (prices.input, prices.cached_input, prices.cache_write, prices.output) == (
        4.0,
        0.2,
        5.0,
        20.0,
    )
    usage = {
        "input_tokens": 1_000_000,
        "cached_tokens": 600_000,
        "cache_write_tokens": 200_000,
        "output_tokens": 100_000,
    }
    # 200K uncached x $4 + 600K read x $0.20 + 200K written x $5 + 100K out x $20
    assert prices.cost(usage) == pytest.approx(0.8 + 0.12 + 1.0 + 2.0)
    assert pricing.table_prices("anthropic/claude-sonnet-5-5") is not None
    haiku = pricing.table_prices("claude-haiku-5-5", input_tokens=150_000)
    assert haiku is not None and haiku.input == 0.5
    assert ModelClient(model="claude-opus-5-5", api_key="k", api="anthropic").can_price()


def test_claude_context_windows() -> None:
    assert limits_for("claude-opus-5-5").context_window == 1_000_000
    assert limits_for("anthropic/claude-opus-4.6").context_window == 1_000_000
    assert limits_for("claude-haiku-4-5").context_window == 200_000
    assert limits_for("claude-haiku-5-5").price_tier_tokens == 100_000


async def test_models_are_listed_with_their_windows_and_prices() -> None:
    client = ModelClient(model="claude-opus-5-5", api_key="k", api="anthropic")

    class _Models:
        def list(self):
            async def gen():
                yield NS(
                    id="claude-opus-5-5", display_name="Claude Opus 5.5", max_input_tokens=1_000
                )
                yield NS(id="claude-new", display_name="New", max_input_tokens=None)

            return gen()

    sdk = NS(models=_Models())
    sdk.with_options = lambda **kwargs: sdk
    client._anthropic._client = sdk

    models = {m.id: m for m in await client.list_models()}
    assert models["claude-opus-5-5"].name == "Claude Opus 5.5"
    assert models["claude-opus-5-5"].context_window == 1_000
    assert models["claude-opus-5-5"].input_price == 4.0
    assert models["claude-new"].input_price is None


# ---------------------------------------------------------------------------
# Through a session: replay, resume, and compaction
# ---------------------------------------------------------------------------


class _ReadHandler(ToolHandler):
    @property
    def name(self) -> str:
        return "read"

    @property
    def description(self) -> str:
        return "Read a file"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"path": {"type": "string"}}}

    async def handle(self, invocation: ToolInvocation) -> ToolOutput:
        return ToolOutput(content="file text")


def _session(client: ModelClient, state: State) -> Session:
    registry = ToolRegistry()
    registry.register(_ReadHandler())
    agent = MagicMock(spec=Agent)
    agent.config = AgentConfig(system_prompt="sys", access="full", model="claude-opus-5-5")
    agent.system_prompt = "sys"
    agent.registry = registry
    agent.sandbox_manager = None
    return Session(agent, client=client, state=state)


async def test_thinking_goes_back_on_the_next_request_and_after_resume(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    client, fake = _client(
        _message(
            _thinking("SIG1"),
            _tool_use("toolu_1", "read", {"path": "a.txt"}),
            stop_reason="tool_use",
        ),
        _message(_thinking("SIG2"), _text("It says: file text")),
        _message(_text("Again.")),
    )
    session = _session(client, State(trace_path=trace))

    await session.run("read a.txt")

    assert fake.requests[1]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "read a.txt"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "SIG1"},
                {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {"path": "a.txt"}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "file text"}],
        },
    ]

    resumed = _session(client, State.from_jsonl(trace.read_bytes()))
    await resumed.run("and again")

    assert fake.requests[2]["messages"] == [
        *fake.requests[1]["messages"],
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "SIG2"},
                {"type": "text", "text": "It says: file text"},
            ],
        },
        {"role": "user", "content": [{"type": "text", "text": "and again"}]},
    ]


async def test_compaction_drops_thinking_blocks(tmp_path: Path) -> None:
    client, fake = _client(
        _message(_thinking("SIG1"), _text("First answer. " * 30)),
        _message(_thinking("SIG2"), _text("Second answer.")),
        _message(_text("Summary of the work.")),
        _message(_text("Third answer.")),
    )
    session = _session(client, State())
    await session.run("first")
    await session.run("second")

    # A tail budget of 4 tokens: the second exchange is kept verbatim after
    # the summary, and the long first answer is summarised.
    session._compact_threshold = lambda: 16  # type: ignore[method-assign]
    result = await session.compact()
    assert result.error is None and result.summary == "Summary of the work."
    del session._compact_threshold  # back to the real threshold

    await session.run("third")
    sent = fake.requests[3]["messages"]
    assert all(block["type"] != "thinking" for m in sent for block in m["content"])
    assert any(block.get("text") == "Second answer." for m in sent for block in m["content"]), sent


# ---------------------------------------------------------------------------
# Older models, recoveries, and what is not retried
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "style"),
    [
        ("claude-opus-5-5", "adaptive"),
        ("claude-opus-4-6", "adaptive"),
        ("claude-future-9", "adaptive"),
        ("claude-haiku-4-5-20251001", "budget"),
        ("anthropic/claude-sonnet-4.5", "budget"),
        ("claude-opus-4-20250514", "budget"),
        ("claude-3-7-sonnet-20250219", "budget"),
        ("claude-3-5-haiku-20241022", "none"),
    ],
)
def test_thinking_style(model: str, style: str) -> None:
    assert thinking_style(model) == style


def test_effort_is_lowered_to_what_the_model_has() -> None:
    assert effort_for("claude-opus-5-5", "xhigh") == "xhigh"
    assert effort_for("claude-opus-4-6", "xhigh") == "high"
    assert effort_for("claude-opus-4-6", "max") == "max"
    assert effort_for("claude-opus-4-5", "max") == "high"
    assert effort_for("claude-haiku-4-5", "high") is None
    assert effort_for("claude-opus-5-5", None) is None


async def test_budget_models_think_with_a_budget_and_no_effort() -> None:
    client, fake = _client(
        _message(_text("ok")),
        _message(_text("ok")),
        model="claude-haiku-4-5",
        reasoning_effort="high",
    )
    await _collect(client, _prompt())
    assert fake.requests[0]["thinking"] == {"type": "enabled", "budget_tokens": 16_384}
    assert "output_config" not in fake.requests[0]

    # Opus 4.5 takes both, its effort capped at high.
    client.set_model("claude-opus-4-5")
    client._anthropic._effort = "max"
    await _collect(client, _prompt())
    assert fake.requests[1]["thinking"] == {"type": "enabled", "budget_tokens": 32_000}
    assert fake.requests[1]["output_config"] == {"effort": "high"}


async def test_budget_models_without_effort_do_not_think() -> None:
    client, fake = _client(_message(_text("ok")), model="claude-haiku-4-5")
    await _collect(client, _prompt())
    assert "thinking" not in fake.requests[0]


async def test_rejected_settings_are_remembered_per_model() -> None:
    client, fake = _client(
        _bad_request("output_config.effort: Extra inputs are not permitted"),
        _bad_request("thinking.type: 'adaptive' is not supported on this model"),
        _message(_text("ok")),
        _message(_text("ok")),
        model="claude-custom-a",
        reasoning_effort="high",
    )
    await _collect(client, _prompt())
    assert fake.requests[0]["output_config"] == {"effort": "high"}
    assert "output_config" not in fake.requests[1]
    # The first retry failed on thinking only after effort was dropped.
    assert fake.requests[1]["thinking"] == {"type": "adaptive"}
    assert "thinking" not in fake.requests[2]

    # Another model starts from the defaults.
    client.set_model("claude-custom-b")
    await _collect(client, _prompt())
    assert fake.requests[3]["thinking"] == {"type": "adaptive"}
    assert fake.requests[3]["output_config"] == {"effort": "high"}


async def test_max_tokens_above_the_models_limit_is_lowered() -> None:
    rejection = _bad_request(
        "max_tokens: 64000 > 32000, which is the maximum allowed number of output tokens"
    )
    client, fake = _client(
        rejection,
        _message(_text("ok")),
        _message(_text("ok")),
        model="claude-opus-4-1",
        reasoning_effort="max",
    )
    await _collect(client, _prompt())
    await _collect(client, _prompt())
    assert fake.requests[0]["max_tokens"] == 64_000
    assert fake.requests[1]["max_tokens"] == 32_000
    assert fake.requests[1]["thinking"] == {"type": "enabled", "budget_tokens": 30_976}
    assert fake.requests[2]["max_tokens"] == 32_000


@pytest.mark.parametrize(
    "failure",
    [_bad_request("messages: roles must alternate"), _server_error()],
)
async def test_other_failures_are_not_retried_here(failure: Exception) -> None:
    client, fake = _client(failure, _message(_text("never sent")))
    events = await _collect(client, _prompt())
    assert len(fake.requests) == 1
    assert events[-1].type == "error"
    # The session retries transient errors; the client leaves them alone.
    assert events[-1].error_kind == ("transient" if "overloaded" in str(failure) else "fatal")


async def test_a_failure_after_output_started_is_not_resent() -> None:
    stale = _bad_request("Invalid `signature` in `thinking` block")
    client, fake = _client(_message(_text("partial"), fail=stale), _message(_text("again")))
    events = await _collect(client, _prompt())
    assert len(fake.requests) == 1
    assert [e.type for e in events] == ["text", "error"]


async def test_a_reply_cut_off_while_thinking_is_an_error() -> None:
    client, _ = _client(_message(_thinking("SIG"), stop_reason="max_tokens"))
    events = await _collect(client, _prompt())
    assert events[-1].type == "error" and events[-1].error_kind == "transient"


def test_openrouter_through_the_anthropic_api_is_priced_from_the_table() -> None:
    priced = ModelClient(
        model="anthropic/claude-opus-4.6",
        base_url="https://openrouter.ai/api",
        api_key="k",
        api="anthropic",
    )
    assert priced.can_price()
    assert priced._priced({"input_tokens": 1_000_000, "output_tokens": 0})["cost_usd"] == 5.0
    unknown = ModelClient(
        model="anthropic/claude-unlisted",
        base_url="https://openrouter.ai/api",
        api_key="k",
        api="anthropic",
    )
    assert not unknown.can_price()


def test_a_reported_cost_is_used() -> None:
    usage = NS(**vars(_usage()), cost=0.42)
    assert usage_of(usage)["cost_usd"] == 0.42


@pytest.mark.parametrize(
    "model",
    [
        "claude-haiku-4-5-20251001",
        "claude-sonnet-4-5",
        "claude-opus-4-5-20251101",
        "anthropic.claude-opus-5-5",
    ],
)
def test_dated_and_prefixed_ids_are_priced(model: str) -> None:
    assert pricing.table_prices(model) is not None
