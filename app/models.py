"""Request/response schemas."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

StreamFormat = Literal["sse", "ndjson"]


class RunRequest(BaseModel):
    """A single headless agy invocation."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(
        min_length=1,
        description="Prompt passed to `agy -p`. This is the user turn of the conversation.",
    )
    model: str | None = Field(
        default=None,
        description="Model slug, e.g. `gemini-3-pro`. Run `GET /v1/models` to list available slugs.",
    )
    effort: str | None = Field(default=None, description="Reasoning effort, e.g. `low`, `medium`, `high`.")
    agent: str | None = Field(default=None, description="Named agent to run the prompt with.")
    conversation_id: str | None = Field(
        default=None,
        description="Resume a specific conversation by id (mutually exclusive with `continue_conversation`).",
    )
    continue_conversation: bool = Field(
        default=False,
        description="Continue the latest conversation in `workdir` (exclusive with `conversation_id`).",
    )
    json_schema: dict[str, Any] | str | None = Field(
        default=None,
        description="JSON Schema (object or JSON-encoded string) that constrains the final response.",
    )
    skip_permissions: bool = Field(
        default=False,
        description="Pass `--dangerously-skip-permissions`. Only enable in a disposable sandbox.",
    )
    workdir: str | None = Field(
        default=None,
        description="Absolute, or relative to `WORKSPACE_ROOT`. Must stay inside the workspace.",
    )
    add_dirs: list[str] = Field(
        default_factory=list,
        description="Extra directories the agent may read. Must stay inside `WORKSPACE_ROOT`.",
    )
    timeout_seconds: int | None = Field(
        default=None,
        ge=1,
        description="Wall-clock budget. Defaults to `DEFAULT_TIMEOUT_SECONDS`, max `MAX_TIMEOUT_SECONDS`.",
    )
    output_format: Literal["json", "text"] = Field(
        default="json",
        description="Buffered response format. Streaming endpoints always use `stream-json`.",
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Opaque caller metadata echoed back on the response. Not passed to agy.",
    )

    @field_validator("effort")
    @classmethod
    def _clean_effort(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not value:
            return None
        if not all(ch.isalnum() or ch in "-_" for ch in value):
            raise ValueError("effort must be alphanumeric (dashes/underscores allowed)")
        return value

    @field_validator("model", "agent", "conversation_id")
    @classmethod
    def _clean_identifier(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @model_validator(mode="after")
    def _exclusive_conversation(self) -> RunRequest:
        if self.conversation_id and self.continue_conversation:
            raise ValueError("conversation_id and continue_conversation are mutually exclusive")
        return self

    def resolved_json_schema(self) -> str | None:
        """Normalise the schema to the string form agy expects."""
        if self.json_schema is None:
            return None
        if isinstance(self.json_schema, str):
            text = self.json_schema.strip()
            if not text:
                return None
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"json_schema is not valid JSON: {exc.msg}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("json_schema must decode to a JSON object")
            return json.dumps(parsed, separators=(",", ":"))
        return json.dumps(self.json_schema, separators=(",", ":"))


class RunResult(BaseModel):
    run_id: str
    ok: bool
    status: str
    exit_code: int
    response: str | None = None
    error: str | None = None
    conversation_id: str | None = None
    structured_output: Any | None = None
    usage: dict[str, Any] | None = None
    num_turns: int | None = None
    duration_seconds: float
    agy_duration_seconds: float | None = None
    stderr: str | None = None
    metadata: dict[str, Any] | None = None


class TerminalCreateRequest(BaseModel):
    """Spawn a long-lived interactive ``agy`` session on a PTY."""

    model_config = ConfigDict(extra="forbid")

    workdir: str | None = Field(
        default=None,
        description="Absolute, or relative to `WORKSPACE_ROOT`. Must stay inside the workspace.",
    )
    cols: int = Field(default=120, ge=20, le=500, description="Initial terminal width.")
    rows: int = Field(default=36, ge=5, le=200, description="Initial terminal height.")
    model: str | None = Field(default=None, description="Model slug passed to `agy --model`.")
    agent: str | None = Field(default=None, description="Named agent passed to `agy --agent`.")
    mode: Literal["accept-edits", "auto", "plan"] | None = Field(
        default=None, description="Agent execution mode."
    )


class TerminalSessionResponse(BaseModel):
    session_id: str
    state: str
    pid: int
    created_at: str
    workdir: str
    command: list[str]
    cols: int
    rows: int
    websocket_path: str
    input_path: str
    status_path: str


class TerminalStatusResponse(BaseModel):
    session_id: str
    state: str
    pid: int
    exit_code: int | None
    cols: int
    rows: int
    bytes_in: int
    bytes_out: int
    subscribers: int
    dropped_chunks: int
    created_at: str
    command: list[str]
    workdir: str


class TerminalListResponse(BaseModel):
    sessions: list[TerminalStatusResponse]


class TerminalInputRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: str = Field(
        min_length=1,
        max_length=100_000,
        description="UTF-8 text written verbatim to the PTY. Use `\\r` for Enter.",
    )


class TerminalResizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cols: int = Field(ge=20, le=500)
    rows: int = Field(ge=5, le=200)


class TerminalActionResponse(BaseModel):
    session_id: str
    ok: bool = True
    bytes_written: int | None = None
    cols: int | None = None
    rows: int | None = None
    state: str = "deleted"


class AuthStatus(BaseModel):
    authenticated: bool
    token_present: bool
    token_path: str
    token_modified_at: str | None = None
    token_age_seconds: int | None = None
    agy_home: str
    agy_home_exists: bool
    files: list[str] = Field(default_factory=list)
    hint: str | None = None


class LoginStartResponse(BaseModel):
    session_id: str
    login_url: str
    expires_at: str
    state: str = "awaiting_code"
    instructions: str


class LoginCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=4096, description="Code shown after approving the login URL.")


class LoginCompleteResponse(BaseModel):
    session_id: str
    authenticated: bool
    token_path: str
    message: str


class LoginStatusResponse(BaseModel):
    session_id: str
    state: str
    login_url: str | None = None
    authenticated: bool
    expires_at: str
    error: str | None = None


class ModelEntry(BaseModel):
    id: str
    label: str | None = None


class ModelsResponse(BaseModel):
    models: list[ModelEntry]
    cached: bool = False
    raw: str | None = None


class AgentsResponse(BaseModel):
    agents: list[ModelEntry]
    cached: bool = False
    raw: str | None = None


class InfoResponse(BaseModel):
    service: str
    version: str
    agy_bin: str
    agy_version: str | None = None
    workspace_root: str
    default_workdir: str
    max_concurrency: int
    auth_required: bool
    authenticated: bool
    keyring_expected: bool


# ---------------------------------------------------------------------------
# Claude Code backend
# ---------------------------------------------------------------------------

#: Mirrors ``app.claude`` (kept literal here to avoid a circular import).
_CLAUDE_MODEL = "claude-haiku-5-5"
_CLAUDE_EFFORT = "low"


class ClaudeRunRequest(BaseModel):
    """A single headless ``claude -p`` invocation. Model and effort are pinned."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, description="Prompt written to `claude -p` on stdin.")
    model: str | None = Field(
        default=None,
        validate_default=True,
        description=f"Optional; only `{_CLAUDE_MODEL}` is accepted. Any other value is rejected (422).",
    )
    effort: str | None = Field(
        default=None,
        validate_default=True,
        description=f"Optional; only `{_CLAUDE_EFFORT}` is accepted. Any other value is rejected (422).",
    )
    session_id: str | None = Field(
        default=None,
        description="Resume a session (`--resume`). Exclusive with `continue_conversation`.",
    )
    continue_conversation: bool = Field(default=False, description="Continue the latest session (`--continue`).")
    max_turns: int | None = Field(default=None, ge=1, le=200, description="`--max-turns`.")
    workdir: str | None = Field(default=None, description="Must stay inside `WORKSPACE_ROOT`.")
    add_dirs: list[str] = Field(default_factory=list, description="Extra dirs (`--add-dir`) inside the workspace.")
    timeout_seconds: int | None = Field(default=None, ge=1, description="Wall-clock budget.")
    metadata: dict[str, Any] | None = Field(default=None, description="Echoed back; not passed to claude.")

    @field_validator("model")
    @classmethod
    def _pinned_model(cls, value: str | None) -> str | None:
        if value is None or value.strip() == _CLAUDE_MODEL:
            return _CLAUDE_MODEL
        raise ValueError(f"the claude backend only runs model '{_CLAUDE_MODEL}'; got '{value}'")

    @field_validator("effort")
    @classmethod
    def _pinned_effort(cls, value: str | None) -> str | None:
        if value is None or value.strip().lower() == _CLAUDE_EFFORT:
            return _CLAUDE_EFFORT
        raise ValueError(f"the claude backend only runs effort '{_CLAUDE_EFFORT}'; got '{value}'")

    @field_validator("session_id")
    @classmethod
    def _clean_session(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        if value.startswith("-") or not all(ch.isalnum() or ch in "-_" for ch in value):
            raise ValueError("session_id must be alphanumeric (dashes/underscores allowed)")
        return value

    @model_validator(mode="after")
    def _exclusive_session(self) -> ClaudeRunRequest:
        if self.session_id and self.continue_conversation:
            raise ValueError("session_id and continue_conversation are mutually exclusive")
        return self


class ClaudeRunResult(BaseModel):
    run_id: str
    backend: str = "claude"
    model: str
    effort: str
    ok: bool
    status: str
    exit_code: int
    output: str = ""
    response: str | None = None
    subtype: str | None = None
    session_id: str | None = None
    is_error: bool = False
    total_cost_usd: float | None = None
    usage: dict[str, Any] | None = None
    num_turns: int | None = None
    duration_seconds: float
    claude_duration_ms: float | None = None
    stderr: str | None = None
    metadata: dict[str, Any] | None = None


class ClaudeInfoResponse(BaseModel):
    backend: str = "claude"
    model: str
    effort: str
    version: str | None = None
    bin: str
    installed: bool


class ClaudeAuthStatus(BaseModel):
    backend: str = "claude"
    model: str
    effort: str
    authenticated: bool
    source: str | None = None
    api_key_present: bool
    oauth_token_present: bool
    credentials_path: str
    credentials_present: bool
    claude_home: str
    claude_home_exists: bool
    hint: str | None = None


class ClaudeChatRequest(BaseModel):
    """Tool-less chat for untrusted input. Model and effort are pinned server-side."""

    model_config = ConfigDict(extra="forbid")

    system: str | None = Field(default=None, min_length=1, max_length=20000)
    command: str | None = Field(default=None, pattern=r"^[a-z0-9-]{1,64}$")
    prompt: str = Field(min_length=1, max_length=20000)

    @model_validator(mode="after")
    def _one_of(self) -> "ClaudeChatRequest":
        if (self.system is None) == (self.command is None):
            raise ValueError("exactly one of 'system' or 'command' is required")
        return self


class ClaudeChatResponse(BaseModel):
    ok: bool = True
    text: str
    model: str
    duration_ms: int
    cost_usd: float | None = None
    command: str | None = None


class AgySessionComplete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(max_length=2048)


class AgyChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=128)
    command: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    prompt: str = Field(min_length=1, max_length=20000)
