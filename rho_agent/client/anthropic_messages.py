"""Client for Anthropic's Messages API (``/v1/messages``).

``ModelClient`` hands its calls to this class when ``api="anthropic"`` (or
``RHO_AGENT_API=anthropic``) is set, or when the base URL is Anthropic's.
Conversation history stays in chat format; each request converts it to
Messages content blocks.

Thinking blocks come back with a ``signature`` and must be sent back unchanged
on later requests. They are stored, in order with the text and tool calls, on
the assistant message's ``response_items``, as the Responses API's encrypted
reasoning is. A thinking block is bound to the history it was produced in: if
an earlier turn is edited (compaction, pruned tool output, a changed tool
list), the API rejects the block. The client then drops every thinking block
that request carried and sends it again, and leaves those blocks out of later
requests too.

Needs the ``anthropic`` extra: ``pip install "rho-agent[anthropic]"``.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

from .model import (
    Message,
    ModelCallError,
    Prompt,
    StreamEvent,
    ToolCall,
    classify_error,
)

ANTHROPIC_ENDPOINT = "https://api.anthropic.com"
DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"

# Output cap per call. Streaming requests can use the models' full output;
# non-streaming ones stay low enough to finish inside the SDK's HTTP timeout.
STREAM_MAX_TOKENS = 64_000
NON_STREAM_MAX_TOKENS = 16_000

# Content block types this client stores and replays.
_THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})
_ANTHROPIC_ITEM_TYPES = _THINKING_TYPES | {"text", "tool_use"}

# Responses reasoning efforts that Anthropic has no level for.
_EFFORT_ALIASES = {"none": "low", "minimal": "low"}
_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

# Tool-use IDs must match ^[a-zA-Z0-9_-]+$. IDs from another provider (a
# session resumed on a different backend) may not.
_BAD_ID_CHARS = re.compile(r"[^a-zA-Z0-9_-]")

_ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0}


def is_anthropic_items(items: list[dict[str, Any]] | None) -> bool:
    """Whether stored ``response_items`` came from this client.

    Responses items (``reasoning``, ``message``, ``function_call``) are left to
    ``ModelClient``; a history holding them is sent as plain text and tool calls.
    """
    return bool(items) and all(i.get("type") in _ANTHROPIC_ITEM_TYPES for i in items or [])


def strip_thinking(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``messages`` without Anthropic thinking blocks in their ``response_items``.

    For use after an edit to earlier turns, which invalidates every later
    thinking block. Responses reasoning is not bound to the history and is kept.
    """
    result: list[dict[str, Any]] = []
    for message in messages:
        items = message.get("response_items")
        if not is_anthropic_items(items):
            result.append(message)
            continue
        kept = [i for i in items if i.get("type") not in _THINKING_TYPES]
        stripped = {k: v for k, v in message.items() if k != "response_items"}
        if any(i.get("type") == "text" for i in kept):
            # Text order still matters when it is split around tool calls.
            stripped["response_items"] = kept
        result.append(stripped)
    return result


def _tool_id(raw: str | None) -> str:
    return _BAD_ID_CHARS.sub("_", raw or "") or "call"


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(p.get("text") or "") for p in content if isinstance(p, dict) and "text" in p
        )
    return "" if content is None else str(content)


def _image_block(url: str) -> dict[str, Any]:
    """An image block from a chat ``image_url``: base64 for data URLs, else a URL source."""
    if url.startswith("data:") and ";base64," in url:
        header, data = url.split(",", 1)
        media_type = header[len("data:") :].split(";", 1)[0] or "image/png"
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        }
    return {"type": "image", "source": {"type": "url", "url": url}}


def _content_blocks(content: Any) -> list[dict[str, Any]]:
    """Convert chat content (a string or text/image_url parts) to content blocks."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            text = str(part)
            if text:
                blocks.append({"type": "text", "text": text})
        elif part.get("type") == "text":
            text = str(part.get("text") or "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif part.get("type") == "image_url":
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if url:
                blocks.append(_image_block(str(url)))
        else:
            blocks.append(part)  # already a Messages block
    return blocks


def _tool_use_block(tool_call: dict[str, Any]) -> dict[str, Any]:
    function = tool_call.get("function") or {}
    raw = function.get("arguments") or "{}"
    try:
        arguments = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        arguments = {}
    if not isinstance(arguments, dict):
        arguments = {}
    return {
        "type": "tool_use",
        "id": _tool_id(tool_call.get("id")),
        "name": function.get("name") or "",
        "input": arguments,
    }


def _assistant_blocks(msg: Message, stale: set[str]) -> list[dict[str, Any]]:
    """Content blocks for one assistant message.

    With stored items the model's own block order is replayed, thinking
    included (unless its signature is in ``stale``). Tool calls are always taken
    from ``tool_calls``, as in ``ModelClient``.
    """
    calls = {tc.get("id"): tc for tc in msg.tool_calls or []}
    blocks: list[dict[str, Any]] = []
    if is_anthropic_items(msg.response_items):
        for item in msg.response_items or []:
            kind = item.get("type")
            if kind == "tool_use":
                tool_call = calls.pop(item.get("id"), None)
                if tool_call is not None:
                    blocks.append(_tool_use_block(tool_call))
            elif kind == "thinking":
                if item.get("signature") in stale:
                    continue
                blocks.append(
                    {
                        "type": "thinking",
                        "thinking": item.get("thinking") or "",
                        "signature": item.get("signature") or "",
                    }
                )
            elif kind == "redacted_thinking":
                if item.get("data") in stale:
                    continue
                blocks.append({"type": "redacted_thinking", "data": item.get("data") or ""})
            elif kind == "text" and item.get("text"):
                blocks.append({"type": "text", "text": item["text"]})
    else:
        text = _text_of(msg.content)
        if text:
            blocks.append({"type": "text", "text": text})
    blocks.extend(_tool_use_block(tc) for tc in calls.values())
    return blocks


def _tool_result_block(msg: Message) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": _tool_id(msg.tool_call_id)}
    if isinstance(msg.content, list):
        content = _content_blocks(msg.content)
        if content:
            block["content"] = content
    elif msg.content:
        block["content"] = str(msg.content)
    return block


def to_anthropic_messages(
    messages: list[Message], stale: set[str] | None = None
) -> list[dict[str, Any]]:
    """Convert chat-format history to Messages API ``messages``.

    Consecutive tool results go into one user message, followed by anything the
    next user message adds (the images a tool returned, for one), so every tool
    call of a turn is answered in a single message. A ``system`` message in the
    history is sent as user text, since not every model accepts the role
    mid-conversation.
    """
    stale = stale or set()
    result: list[dict[str, Any]] = []

    def append(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if result and result[-1]["role"] == role:
            result[-1]["content"].extend(blocks)
        else:
            result.append({"role": role, "content": blocks})

    for msg in messages:
        if msg.role == "assistant":
            append("assistant", _assistant_blocks(msg, stale))
        elif msg.role == "tool":
            append("user", [_tool_result_block(msg)])
        elif msg.role == "system":
            text = _text_of(msg.content)
            if text:
                append("user", [{"type": "text", "text": f"[System message]\n{text}"}])
        else:
            append("user", _content_blocks(msg.content))
    return result


def to_anthropic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert chat-format function tools to Messages tool definitions."""
    converted: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function")
        if tool.get("type") != "function" or not isinstance(function, dict):
            converted.append(tool)  # already a Messages tool
            continue
        definition: dict[str, Any] = {
            "name": function.get("name"),
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        }
        if function.get("description"):
            definition["description"] = function["description"]
        if function.get("strict"):
            definition["strict"] = True
        converted.append(definition)
    return converted


def to_anthropic_tool_choice(tool_choice: Any) -> dict[str, Any] | None:
    """Convert a chat-format ``tool_choice``; ``None`` leaves the API default.

    A forced choice ("required" or a named function) is sent as "auto": current
    models reject forced tool use.
    """
    if tool_choice == "none":
        return {"type": "none"}
    if tool_choice in ("auto", "required") or isinstance(tool_choice, dict):
        return {"type": "auto"}
    return None


def to_anthropic_effort(effort: str | None) -> str | None:
    """Map a reasoning effort onto ``output_config.effort``."""
    if not effort:
        return None
    effort = _EFFORT_ALIASES.get(effort, effort)
    if effort not in _EFFORTS:
        raise ValueError(
            f"reasoning_effort {effort!r} has no Anthropic equivalent; "
            "use low, medium, high, xhigh or max"
        )
    return effort


def to_anthropic_format(response_format: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a chat-format ``response_format`` to ``output_config.format``."""
    if response_format.get("type") != "json_schema":
        return None
    schema = response_format.get("json_schema")
    if isinstance(schema, dict) and isinstance(schema.get("schema"), dict):
        return {"type": "json_schema", "schema": schema["schema"]}
    if isinstance(response_format.get("schema"), dict):
        return {"type": "json_schema", "schema": response_format["schema"]}
    return None


# --- Responses back to events ------------------------------------------------


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def usage_of(usage: Any) -> dict[str, Any]:
    """Token counts from a Messages usage object.

    Anthropic's ``input_tokens`` leaves out tokens read from or written to the
    prompt cache. They are added back, so ``input_tokens`` is the whole prompt
    as on the other backends (compaction is triggered on it), and the cache
    reads and writes are reported separately for pricing.
    """
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0}
    uncached = _field(usage, "input_tokens") or 0
    read = _field(usage, "cache_read_input_tokens") or 0
    written = _field(usage, "cache_creation_input_tokens") or 0
    details = _field(usage, "output_tokens_details")
    return {
        "input_tokens": uncached + read + written,
        "output_tokens": _field(usage, "output_tokens") or 0,
        "cached_tokens": read,
        "cache_write_tokens": written,
        "reasoning_tokens": _field(details, "thinking_tokens") or 0,
    }


def _store_items(content: list[Any]) -> list[dict[str, Any]] | None:
    """The response's blocks to store on the message, or None when no thinking came back."""
    items: list[dict[str, Any]] = []
    for block in content:
        kind = _field(block, "type")
        if kind == "thinking":
            items.append(
                {
                    "type": "thinking",
                    "thinking": _field(block, "thinking") or "",
                    "signature": _field(block, "signature") or "",
                }
            )
        elif kind == "redacted_thinking":
            items.append({"type": "redacted_thinking", "data": _field(block, "data") or ""})
        elif kind == "text":
            text = _field(block, "text") or ""
            if text:
                items.append({"type": "text", "text": text})
        elif kind == "tool_use":
            items.append({"type": "tool_use", "id": _field(block, "id")})
    if any(i["type"] in _THINKING_TYPES for i in items):
        return items
    return None


def _tool_calls(message: Any) -> list[ToolCall]:
    content = list(_field(message, "content") or [])
    truncated = _field(message, "stop_reason") == "max_tokens"
    calls: list[ToolCall] = []
    for index, block in enumerate(content):
        if _field(block, "type") != "tool_use":
            continue
        arguments = _field(block, "input")
        parse_error = None
        if not isinstance(arguments, dict):
            arguments, parse_error = {}, "arguments must be a JSON object"
        if truncated and index == len(content) - 1:
            parse_error = "the response hit max_tokens before the arguments were complete"
        calls.append(
            ToolCall(
                id=_field(block, "id"),
                name=_field(block, "name") or "",
                arguments=arguments,
                parse_error=parse_error,
            )
        )
    return calls


def _message_text(message: Any) -> str:
    return "\n\n".join(
        _field(b, "text")
        for b in _field(message, "content") or []
        if _field(b, "type") == "text" and _field(b, "text")
    )


def _stop_error(message: Any) -> StreamEvent | None:
    """An error event for a response that stopped without a usable answer."""
    reason = _field(message, "stop_reason")
    if reason == "refusal":
        details = _field(message, "stop_details")
        category = _field(details, "category")
        explanation = _field(details, "explanation")
        text = "The model declined the request (refusal"
        text += f", category {category})" if category else ")"
        if explanation:
            text += f": {explanation}"
        return StreamEvent(type="error", content=text, error_kind="policy_refusal")
    if reason == "model_context_window_exceeded":
        return StreamEvent(
            type="error",
            content="model_context_window_exceeded: the context window is full",
            error_kind="context_overflow",
        )
    return None


def _is_stale_thinking_error(exc: BaseException) -> bool:
    """A 400 rejecting a thinking block whose history changed."""
    if getattr(exc, "status_code", None) != 400:
        return False
    text = str(exc).lower()
    return "signature" in text and "thinking" in text


def _is_thinking_config_error(exc: BaseException) -> bool:
    """A 400 from a model that does not accept ``thinking: {type: "adaptive"}``."""
    if getattr(exc, "status_code", None) != 400:
        return False
    text = str(exc).lower()
    return "thinking" in text and "signature" not in text and "adaptive" in text


def _signatures(messages: list[dict[str, Any]]) -> set[str]:
    found: set[str] = set()
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") == "thinking" and block.get("signature"):
                found.add(block["signature"])
            elif block.get("type") == "redacted_thinking" and block.get("data"):
                found.add(block["data"])
    return found


def _without_thinking(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            content = [b for b in content if b.get("type") not in _THINKING_TYPES]
            if not content:
                continue
            message = {**message, "content": content}
        result.append(message)
    return result


def _error_event(exc: BaseException) -> StreamEvent:
    status = getattr(exc, "status_code", None)
    message = getattr(exc, "message", None) or str(exc)
    content = f"API error {status} (after retries): {message}" if status else str(exc)
    return StreamEvent(type="error", content=content, error_kind=classify_error(exc))


class AnthropicMessagesClient:
    """Streaming client for ``/v1/messages``, with the same calls as ``ChatCompletionsClient``.

    Every request asks for adaptive thinking and enables automatic prompt
    caching, so each call reuses the cached system prompt, tools and history
    from the one before. ``temperature`` is not sent: current models reject it.
    """

    def __init__(
        self,
        model: str,
        *,
        api_key: str,
        base_url: str | None = None,
        timeout: float | None = None,
        reasoning_effort: str | None = None,
        response_format: dict[str, Any] | None = None,
        streaming: bool = True,
        max_tokens: int | None = None,
    ) -> None:
        try:
            from anthropic import AsyncAnthropic
        except ImportError as e:  # pragma: no cover - depends on the install
            raise ImportError(
                "The Anthropic backend needs the anthropic package: "
                'pip install "rho-agent[anthropic]"'
            ) from e
        # The key and endpoint are always passed, so the SDK never falls back to
        # ANTHROPIC_API_KEY, ANTHROPIC_BASE_URL or a saved profile.
        self._client = AsyncAnthropic(
            api_key=api_key,
            base_url=base_url or ANTHROPIC_ENDPOINT,
            timeout=600.0 if timeout is None else timeout,
            max_retries=8,
        )
        self._model = model
        self._effort = to_anthropic_effort(reasoning_effort)
        self._format = to_anthropic_format(response_format) if response_format else None
        self._streaming = streaming
        self._max_tokens = max_tokens
        self._send_thinking = True
        # Signatures of thinking blocks the API rejected; never sent again.
        self._stale: set[str] = set()

    @property
    def sdk_client(self) -> Any:
        return self._client

    def set_model(self, model: str) -> None:
        self._model = model

    async def list_models(self) -> list[dict[str, Any]]:
        """The models this key can use, in the shape ``parse_catalog`` reads."""
        entries: list[dict[str, Any]] = []
        async for model in self._client.with_options(timeout=5.0, max_retries=0).models.list():
            entries.append(
                {
                    "id": model.id,
                    "name": getattr(model, "display_name", "") or "",
                    "context_length": getattr(model, "max_input_tokens", None),
                    "supported_parameters": ["tools"],
                }
            )
        return entries

    # --- Requests ---

    def _request(
        self,
        prompt: Prompt | None,
        messages: list[dict[str, Any]],
        *,
        structured: bool,
        streaming: bool,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens
            or (STREAM_MAX_TOKENS if streaming else NON_STREAM_MAX_TOKENS),
            "messages": messages,
            # Caches the longest prefix of each request for the next one.
            "cache_control": {"type": "ephemeral"},
        }
        if prompt is not None and prompt.system:
            kwargs["system"] = prompt.system
        if self._send_thinking:
            kwargs["thinking"] = {"type": "adaptive"}
        output_config: dict[str, Any] = {}
        if self._effort:
            output_config["effort"] = self._effort
        if structured and self._format:
            output_config["format"] = self._format
        if output_config:
            kwargs["output_config"] = output_config
        if prompt is not None and prompt.tools:
            kwargs["tools"] = to_anthropic_tools(prompt.tools)
            choice = to_anthropic_tool_choice(prompt.tool_choice)
            if choice is not None:
                kwargs["tool_choice"] = choice
        return kwargs

    def _recover(self, exc: BaseException, kwargs: dict[str, Any]) -> bool:
        """Adjust ``kwargs`` after a rejected request; True if it is worth sending again."""
        if _is_stale_thinking_error(exc):
            carried = _signatures(kwargs["messages"])
            if not carried:
                return False
            self._stale |= carried
            kwargs["messages"] = _without_thinking(kwargs["messages"])
            return True
        if _is_thinking_config_error(exc) and "thinking" in kwargs:
            self._send_thinking = False
            kwargs.pop("thinking")
            return True
        return False

    async def _final_message(self, kwargs: dict[str, Any]) -> Any:
        """One request, streamed or not, returning the finished message."""
        from anthropic import APIStatusError

        for _ in range(3):
            try:
                if self._streaming:
                    async with self._client.messages.stream(**kwargs) as stream:
                        return await stream.get_final_message()
                return await self._client.messages.create(**kwargs)
            except APIStatusError as e:
                if not self._recover(e, kwargs):
                    raise
        raise ModelCallError("request rejected after recovery attempts", "fatal")

    def _history(self, prompt: Prompt) -> list[dict[str, Any]]:
        return to_anthropic_messages(prompt.messages, self._stale)

    # --- Calls used by ModelClient ---

    async def stream(self, prompt: Prompt) -> AsyncIterator[StreamEvent]:
        """Stream a response, reported as the same events as ``ModelClient.stream``."""
        if not self._streaming:
            async for event in self._stream_via_complete(prompt):
                yield event
            return

        from anthropic import APIStatusError

        kwargs = self._request(prompt, self._history(prompt), structured=True, streaming=True)
        message: Any = None
        try:
            for _ in range(3):
                emitted = False
                try:
                    async with self._client.messages.stream(**kwargs) as stream:
                        text_blocks = 0
                        async for event in stream:
                            if event.type == "content_block_start":
                                if _field(event.content_block, "type") == "text":
                                    if text_blocks:
                                        yield StreamEvent(type="text", content="\n\n")
                                    text_blocks += 1
                            elif event.type == "text" and event.text:
                                emitted = True
                                yield StreamEvent(type="text", content=event.text)
                        message = await stream.get_final_message()
                    break
                except APIStatusError as e:
                    # A rejected request fails before any output, so it can be resent.
                    if emitted or not self._recover(e, kwargs):
                        raise
        except Exception as e:
            yield _error_event(e)
            return
        if message is None:
            yield StreamEvent(
                type="error", content="request rejected after recovery attempts", error_kind="fatal"
            )
            return

        async for event in self._finish(message):
            yield event

    async def _finish(self, message: Any) -> AsyncIterator[StreamEvent]:
        failure = _stop_error(message)
        if failure is not None:
            yield failure
            return
        for tool_call in _tool_calls(message):
            yield StreamEvent(type="tool_call", tool_call=tool_call)
        yield StreamEvent(
            type="done",
            usage=usage_of(_field(message, "usage")),
            stop_reason=_field(message, "stop_reason"),
            response_items=_store_items(list(_field(message, "content") or [])),
        )

    async def _stream_via_complete(self, prompt: Prompt) -> AsyncIterator[StreamEvent]:
        kwargs = self._request(prompt, self._history(prompt), structured=True, streaming=False)
        try:
            message = await self._final_message(kwargs)
        except Exception as e:
            yield _error_event(e)
            return
        text = _message_text(message)
        if text and _stop_error(message) is None:
            yield StreamEvent(type="text", content=text)
        async for event in self._finish(message):
            yield event

    async def _text_call(self, kwargs: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        message = await self._final_message(kwargs)
        failure = _stop_error(message)
        if failure is not None:
            raise ModelCallError(
                failure.content or "response failed", failure.error_kind or "fatal"
            )
        return _message_text(message), usage_of(_field(message, "usage"))

    async def complete(self, messages: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        """Non-streaming completion of chat-format messages: ``(content, usage)``.

        A leading system message becomes the system prompt. A failure is
        returned as the content, not raised.
        """
        system = ""
        if messages and messages[0].get("role") == "system":
            system = _text_of(messages[0].get("content"))
            messages = messages[1:]
        history = [
            Message(
                role=m["role"],
                content=m.get("content"),
                tool_calls=m.get("tool_calls"),
                tool_call_id=m.get("tool_call_id"),
                response_items=m.get("response_items"),
            )
            for m in messages
        ]
        prompt = Prompt(system=system, messages=history)
        kwargs = self._request(
            prompt,
            to_anthropic_messages(history, self._stale),
            structured=True,
            streaming=self._streaming,
        )
        try:
            return await self._text_call(kwargs)
        except ModelCallError as e:
            return f"Error: {e}", dict(_ZERO_USAGE)
        except Exception as e:
            return _error_event(e).content or f"Error: {e}", dict(_ZERO_USAGE)

    async def complete_prompt(self, prompt: Prompt) -> tuple[str, dict[str, Any]]:
        """Non-streaming completion from a Prompt, keeping its system and tools prefix.

        Raises:
            ModelCallError: if the call fails.
        """
        kwargs = self._request(
            prompt, self._history(prompt), structured=False, streaming=self._streaming
        )
        try:
            return await self._text_call(kwargs)
        except ModelCallError:
            raise
        except Exception as e:
            raise ModelCallError(_error_event(e).content or str(e), classify_error(e)) from e
