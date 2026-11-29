"""Harbor installed-agent adapter for rho-agent.

Harbor installs rho-agent inside the task container and runs
``rho_agent.eval.harbor.runner`` there. Written against Harbor 0.25.

Example::

    harbor run -d terminal-bench/terminal-bench@4.1.0 \\
        -a rho_agent.eval.harbor.agent:RhoAgent -m openai/gpt-6.1-sol \\
        --ak install_source=git --ak version=<branch-or-sha> \\
        --ak bash_only=true --ak cost_ceiling_usd=4
"""

from __future__ import annotations

import json
import re
import shlex
from importlib import metadata
from pathlib import PurePosixPath
from typing import Literal, override
from urllib.parse import quote

from harbor.agents.agent_auth_resolution import (
    ModelConnectionSpec,
    ProviderAccess,
    require_model_api_key,
)
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, with_prompt_template
from harbor.agents.options import InstalledAgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.model_api_format import ModelApiFormat
from pydantic import Field

DEFAULT_REPO_URL = "https://github.com/smith-nathanh/rho-agent.git"
# Python for the agent's own virtualenv, independent of the task image's Python.
AGENT_PYTHON_VERSION = "3.12"
# Under the agent user's home so installation needs no root.
VENV_DIR = "$HOME/.rho-agent/venv"

_UV_ON_PATH = (
    'if [ -f "$HOME/.local/bin/env" ]; then . "$HOME/.local/bin/env"; '
    'else export PATH="$HOME/.local/bin:$PATH"; fi'
)

# Debian moved bullseye's security repository to archive.debian.org in 2026;
# the old URL still serves the index but 404s on the packages, so apt installs
# fail on bullseye task images. Repoint it before installing anything (the
# change also lets a task's own test script install packages).
_ARCHIVED_DEBIAN_SECURITY = (
    "if [ -r /etc/os-release ] && . /etc/os-release"
    ' && [ "${VERSION_CODENAME:-}" = bullseye ]; then'
    " for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list; do"
    ' [ -f "$f" ] && sed -i -E'
    " 's#https?://(deb|security)\\.debian\\.org/debian-security#"
    'http://archive.debian.org/debian-security#g\' "$f";'
    " done; fi; true"
)


_GITHUB_REPO = re.compile(
    r"^(?:(?:git\+)?https?://(?:www\.)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<repo>[\w.-]+/[\w.-]+?)(?:\.git)?/?$"
)


def _github_repo(url: str) -> str | None:
    """``owner/name`` of a GitHub repository URL (https, ssh or scp-style), else None."""
    match = _GITHUB_REPO.match(url)
    return match["repo"] if match else None


class RhoAgentOptions(InstalledAgentOptions):
    """Options accepted as ``--ak key=value`` or ``kwargs`` in a job config.

    ``version`` (inherited) is the PyPI version, or the git branch, tag or
    commit when ``install_source`` is ``git``. ``reasoning_effort`` is also
    inherited and is set with Harbor's ``--effort``.
    """

    install_source: Literal["pypi", "git"] = Field(
        default="pypi", description="Install rho-agent from PyPI or from a git repository."
    )
    repo_url: str = Field(
        default=DEFAULT_REPO_URL, description="Repository used when install_source is git."
    )
    bash_only: bool = Field(
        default=False, description="Give the agent only the bash tool (no read, grep, edit)."
    )
    view_image: bool | None = Field(
        default=None,
        description=(
            "Give the agent the view_image tool. Omit for the default: on, except with "
            "bash_only. Set true with bash_only for bash plus images."
        ),
    )
    enable_confirm_done: bool = Field(
        default=True,
        description="Ask the agent to verify its work before it is allowed to finish.",
    )
    confirm_done_max: int = Field(
        default=3, ge=0, description="Maximum verification rounds before finishing anyway."
    )
    enable_reviewer: bool = Field(
        default=False, description="Run a separate review pass after the agent finishes."
    )
    reviewer_max_iterations: int = Field(
        default=1, ge=0, description="Maximum review-and-revise loops."
    )
    temperature: float | None = Field(
        default=None, description="Sampling temperature. Omit for the provider default."
    )
    cost_ceiling_usd: float = Field(
        default=0.0, ge=0, description="Stop the agent at this cost per task. 0 disables."
    )
    max_wall_seconds: float = Field(
        default=0.0,
        ge=0,
        description=(
            "Stop the agent after this many seconds so it exits cleanly and is graded. "
            "Set it below the task's agent timeout. 0 disables."
        ),
    )
    max_call_seconds: float = Field(
        default=1200.0,
        ge=0,
        description="Abandon and retry a single model call after this long. 0 disables.",
    )
    auto_compact: bool = Field(
        default=True,
        description="Summarize older history automatically when the context grows large.",
    )
    compact_threshold: float | None = Field(
        default=None,
        gt=0,
        le=1,
        description=(
            "Compact when input reaches this fraction of the context window. "
            "Omit for the default (0.7, kept below any higher price tier)."
        ),
    )
    compact_at_tokens: int | None = Field(
        default=None,
        gt=0,
        description="Compact at this exact input token count. Wins over compact_threshold.",
    )


def _require_key(connection, agent_name: str) -> None:
    """A provider's public endpoint needs a key; a server you name may not."""
    if not connection.user_supplied_base_url:
        require_model_api_key(connection, agent_name)


class RhoAgent(BaseInstalledAgent):
    """Runs rho-agent inside Harbor's task environment."""

    options_model = RhoAgentOptions
    options: RhoAgentOptions

    capabilities = AgentCapabilities(
        base_url=True,
        reasoning_effort=True,
        atif=True,
        # Skills are copied to ~/.agents/skills, where rho-agent looks for them.
        skills=True,
        # MCP servers reach the runner as JSON in RHO_AGENT_MCP_SERVERS.
        mcp_servers=True,
        mcp_http_headers=True,
    )

    # The runner uses rho-agent's own ModelClient: the Responses API, falling
    # back to Chat Completions on servers without it, or Anthropic's Messages
    # API for anthropic/ models (RHO_AGENT_API=anthropic). Harbor hands the
    # provider's key and endpoint to the container as RHO_AGENT_API_KEY and
    # RHO_AGENT_BASE_URL, the variables ModelClient reads.
    MODEL_CONNECTION = ModelConnectionSpec(
        default_provider="openai",
        supported_api_formats=[
            ModelApiFormat.OPENAI_RESPONSES,
            ModelApiFormat.OPENAI_CHAT_COMPLETIONS,
            ModelApiFormat.ANTHROPIC_MESSAGES,
        ],
        default_api_format_by_provider={
            "anthropic": ModelApiFormat.ANTHROPIC_MESSAGES,
            "default": ModelApiFormat.OPENAI_RESPONSES,
        },
        agent_provider_access=ProviderAccess(
            api_key_candidate_names=["RHO_AGENT_API_KEY"],
            base_url_candidate_names=["RHO_AGENT_BASE_URL"],
        ),
        api_key_destination_names={"default": "RHO_AGENT_API_KEY"},
        base_url_destination_names={"default": "RHO_AGENT_BASE_URL"},
        # Pass the provider's endpoint (e.g. OpenRouter's) to the container.
        inject_default_base_url=True,
    )

    @classmethod
    @override
    def check_model_credentials(cls, connection, *, kwargs, env, explicit_env=None):
        _require_key(connection, cls.name())

    @staticmethod
    @override
    def name() -> str:
        return "rho-agent"

    @override
    def version(self) -> str | None:
        if self._version:
            return self._version
        try:
            return metadata.version("rho-agent")
        except metadata.PackageNotFoundError:
            return None

    @override
    def get_version_command(self) -> str:
        return (
            f"{VENV_DIR}/bin/python -c "
            "\"import importlib.metadata; print(importlib.metadata.version('rho-agent'))\""
        )

    # --- install ---

    def _package_spec(self) -> str:
        """The requirement passed to ``uv pip install``.

        For a GitHub repository the git source installs from GitHub's source
        archive of the ref, which needs no git in the sandbox. Daytona v2 puts
        its own minimal git first on PATH, and that git cannot run the
        ``git submodule`` step of uv's git install.

        The ``mcp`` extra is added when the task has MCP servers, and the
        ``anthropic`` extra when the model is called through the Messages API.
        """
        extras = []
        if self._uses_messages_api():
            extras.append("anthropic")
        if self.mcp_servers:
            extras.append("mcp")
        name = f"rho-agent[{','.join(extras)}]" if extras else "rho-agent"
        if self.options.install_source == "git":
            repo = self.options.repo_url
            github = _github_repo(repo)
            if github is not None:
                ref = quote(self._version or "HEAD", safe="/")
                return f"{name} @ https://github.com/{github}/archive/{ref}.tar.gz"
            ref = f"@{self._version}" if self._version else ""
            return f"{name} @ git+{repo}{ref}"
        pin = f"=={self._version}" if self._version else ""
        return f"{name}{pin}"

    def _uses_messages_api(self) -> bool:
        if not self.model_name:
            return False
        return self.model_connection.model_api_format == ModelApiFormat.ANTHROPIC_MESSAGES

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        await self.exec_as_root(environment, command=_ARCHIVED_DEBIAN_SECURITY)
        await self.ensure_system_dependencies(environment, ("curl", "bash", "git"))
        python_version = shlex.quote(AGENT_PYTHON_VERSION)
        await self.exec_as_agent(
            environment,
            command=(
                "set -euo pipefail; "
                "if ! command -v uv >/dev/null 2>&1; then"
                "  curl -LsSf https://astral.sh/uv/install.sh | sh;"
                " fi && "
                f"{_UV_ON_PATH} && "
                # A private Python keeps the agent independent of the task
                # image, which may ship an old interpreter or none at all.
                f"uv python install {python_version} && "
                f'rm -rf "{VENV_DIR}" && '
                f'uv venv --python {python_version} "{VENV_DIR}" && '
                f'uv pip install --python "{VENV_DIR}/bin/python" '
                f"{shlex.quote(self._package_spec())} && "
                f'"{VENV_DIR}/bin/python" -c "import rho_agent.eval.harbor.runner"'
            ),
        )

    # --- skills and MCP ---

    def _skills_command(self) -> str | None:
        """Copy the task's skills to ``~/.agents/skills``, where rho-agent finds them.

        ``cp -R dir/.`` copies hidden files and does not fail on an empty
        folder. A failed copy is reported and the agent runs without the skills.
        """
        if not self.skills_dir:
            return None
        # Built as a string: PurePosixPath drops a trailing ".".
        source = shlex.quote(str(self.skills_dir).rstrip("/") + "/.")
        return (
            'mkdir -p "$HOME/.agents/skills" && '
            f'cp -R {source} "$HOME/.agents/skills/" || '
            f"echo 'rho-agent: could not copy skills from '{source} >&2"
        )

    def _mcp_servers_json(self) -> str | None:
        """The task's MCP servers as JSON for the runner.

        Header values are replaced by ``${VAR}`` references to Harbor's private
        variables (passed in the exec env), so no credential is in the JSON.
        """
        if not self.mcp_servers:
            return None
        header_refs = self.mcp_header_env.refs
        servers = []
        for server in self.mcp_servers:
            entry: dict[str, object] = {"name": server.name, "transport": server.transport}
            if server.transport == "stdio":
                entry["command"] = server.command
                entry["args"] = list(server.args)
            else:
                entry["url"] = server.url
                refs = header_refs.get(server.name)
                if refs:
                    entry["headers"] = {name: f"${{{var}}}" for name, var in refs.items()}
            servers.append(entry)
        return json.dumps(servers)

    # --- run ---

    def _runner_env(self) -> dict[str, str]:
        """Environment for the runner process: credentials plus runner settings."""
        if not self.model_name:
            raise ValueError("A model is required, in the form provider/model_name")

        access = self.model_connection
        _require_key(access, self.name())
        opts = self.options
        env: dict[str, str] = {
            **access.env,
            "RHO_AGENT_MODEL": self._model_id(),
            "RHO_AGENT_LOGS_DIR": str(self.environment_logs_dir),
            "RHO_AGENT_CONFIRM_DONE": "1" if opts.enable_confirm_done else "0",
            "RHO_AGENT_CONFIRM_DONE_MAX": str(opts.confirm_done_max),
            "RHO_AGENT_MAX_CALL_SECONDS": str(opts.max_call_seconds),
        }
        if access.model_api_format == ModelApiFormat.ANTHROPIC_MESSAGES:
            env["RHO_AGENT_API"] = "anthropic"
        if opts.enable_reviewer:
            env["RHO_AGENT_ENABLE_REVIEWER"] = "1"
            env["RHO_AGENT_REVIEWER_MAX_ITERATIONS"] = str(opts.reviewer_max_iterations)
        if opts.temperature is not None:
            env["RHO_AGENT_TEMPERATURE"] = str(opts.temperature)
        if opts.reasoning_effort:
            env["RHO_AGENT_REASONING_EFFORT"] = opts.reasoning_effort
        if opts.cost_ceiling_usd > 0:
            env["RHO_AGENT_COST_CEILING_USD"] = str(opts.cost_ceiling_usd)
        if opts.max_wall_seconds > 0:
            env["RHO_AGENT_MAX_WALL_SECONDS"] = str(opts.max_wall_seconds)
        if opts.view_image is not None:
            env["RHO_AGENT_VIEW_IMAGE"] = "1" if opts.view_image else "0"
        if not opts.auto_compact:
            env["RHO_AGENT_AUTO_COMPACT"] = "0"
        if opts.compact_threshold is not None:
            env["RHO_AGENT_COMPACT_THRESHOLD"] = str(opts.compact_threshold)
        if opts.compact_at_tokens is not None:
            env["RHO_AGENT_COMPACT_AT_TOKENS"] = str(opts.compact_at_tokens)
        if self.skills_dir:
            env["RHO_AGENT_TASK_SKILLS"] = "1"
        if servers := self._mcp_servers_json():
            env["RHO_AGENT_MCP_SERVERS"] = servers
            env.update(self.mcp_header_env.env)
        return env

    def _model_id(self) -> str:
        """The model name the provider's API expects, without Harbor's provider prefix."""
        if self.skip_model_parsing:
            return self.model_name
        return self._parsed_model_name or self.model_name

    def _run_command(self, instruction: str) -> str:
        logs = PurePosixPath(self.environment_logs_dir)
        flags = " --bash-only" if self.options.bash_only else ""
        return (
            f"mkdir -p {shlex.quote(str(logs))} && "
            f'"{VENV_DIR}/bin/python" -B -m rho_agent.eval.harbor.runner '
            f'{shlex.quote(instruction)} "$(pwd)"{flags} '
            f"2>&1 </dev/null | tee {shlex.quote(str(logs / 'stdout.txt'))}"
        )

    @with_prompt_template
    @override
    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        env = self._runner_env()
        self.logger.info(
            "Running rho-agent: model=%s bash_only=%s confirm_done=%s reviewer=%s "
            "effort=%s cost_ceiling_usd=%s max_wall_seconds=%s skills=%s mcp_servers=%s",
            env["RHO_AGENT_MODEL"],
            self.options.bash_only,
            self.options.enable_confirm_done,
            self.options.enable_reviewer,
            self.options.reasoning_effort,
            self.options.cost_ceiling_usd,
            self.options.max_wall_seconds,
            bool(self.skills_dir),
            [server.name for server in self.mcp_servers],
        )
        if skills_command := self._skills_command():
            await self.exec_as_agent(environment, command=skills_command)
        await self.exec_as_agent(environment, command=self._run_command(instruction), env=env)

    # --- results ---

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        """Fill token usage and cost from the logs the runner wrote.

        ``tokens.json`` is rewritten after every tool call. If it is missing or
        unreadable, usage is rebuilt from the append-only ``trace.jsonl``, which
        survives a killed process.
        """
        tokens_path = self.logs_dir / "tokens.json"
        if tokens_path.exists():
            try:
                data = json.loads(tokens_path.read_text())
                context.n_input_tokens = data.get("input", 0)
                context.n_output_tokens = data.get("output", 0)
                context.n_cache_tokens = data.get("cached", 0)
                if "cost_usd" in data:
                    context.cost_usd = data["cost_usd"]
                return
            except Exception as e:
                self.logger.warning(f"Failed to parse tokens.json: {e}")

        trace_path = self.logs_dir / "trace.jsonl"
        if not trace_path.exists():
            return
        try:
            from rho_agent.core.state import State

            usage = State.from_jsonl(trace_path.read_bytes()).usage
            context.n_input_tokens = int(usage["input_tokens"])
            context.n_output_tokens = int(usage["output_tokens"])
            context.n_cache_tokens = int(usage["cached_tokens"])
            context.cost_usd = float(usage["cost_usd"])
        except Exception as e:
            self.logger.warning(f"Failed to rebuild usage from trace.jsonl: {e}")


__all__ = ["RhoAgent", "RhoAgentOptions"]
