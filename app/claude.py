"""Wrapper around the Claude Code CLI (``claude``), the second backend.

Policy
------
The Claude Code harness only ever runs ``CLAUDE_MODEL`` at ``CLAUDE_EFFORT``.
Both are module constants, not settings: every invocation passes them as CLI
flags *and* pins them in the child environment, after stripping any inherited
model overrides. Requests may name them only to have any other value rejected.

Design notes
------------
* The prompt is written to the child's stdin (``claude -p`` reads it from
  there when no positional prompt is given). It is never put on the command
  line and never passes through a shell, so it cannot be parsed as a flag.
* Callers cannot add arbitrary CLI arguments; argv is built only from the
  validated fields of :class:`ClaudeRun`.
* Process-group handling, output caps and the stdout/stderr readers are
  shared with :mod:`app.agy`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .agy import (
    _AUTH,
    _EOF,
    _LINE_ERROR,
    _TIMEOUT,
    _collect,
    _drain_quietly,
    _readline_race,
    _terminate,
    clip,
    new_run_id,
    strip_ansi,
    utc_now_iso,
)
from .config import Settings
from .errors import ApiError

#: The only model the Claude Code backend will ever run. Not configurable.
CLAUDE_MODEL = "claude-haiku-5-5"
#: The only effort level the Claude Code backend will ever run. Not configurable.
CLAUDE_EFFORT = "low"


#: Inherited variables that could change the model. They are dropped and then
#: re-set to the pinned value.
_MODEL_ENV_EXACT = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_EFFORT_LEVEL",
)
_MODEL_ENV_PREFIX = "ANTHROPIC_DEFAULT_"

_AUTH_HINTS = (
    "invalid api key",
    "please run /login",
    "not logged in",
    "authentication_error",
    "oauth token has expired",
    "oauth token revoked",
    "missing api key",
    "could not resolve authentication",
)

_ERROR_PREFIX = "claude"


@dataclass(slots=True)
class ClaudeRun:
    """A fully-resolved ``claude -p`` invocation."""

    prompt: str
    workdir: Path
    output_format: Literal["json", "stream-json"] = "json"
    session_id: str | None = None
    continue_conversation: bool = False
    max_turns: int | None = None
    timeout_seconds: int = 900
    add_dirs: tuple[str, ...] = field(default_factory=tuple)

    @property
    def model(self) -> str:
        return CLAUDE_MODEL

    @property
    def effort(self) -> str:
        return CLAUDE_EFFORT

    def to_argv(self, settings: Settings) -> list[str]:
        argv: list[str] = [
            settings.claude_bin,
            "-p",
            "--output-format",
            self.output_format,
            "--model",
            CLAUDE_MODEL,
            "--effort",
            CLAUDE_EFFORT,
            # Always full permissions (user requirement). claude refuses this
            # flag as root; the container runs as an unprivileged user.
            "--dangerously-skip-permissions",
        ]
        if self.output_format == "stream-json":
            argv.append("--verbose")  # required by claude for stream-json in print mode
        if self.session_id:
            argv += ["--resume", self.session_id]
        elif self.continue_conversation:
            argv.append("--continue")
        if self.max_turns:
            argv += ["--max-turns", str(self.max_turns)]
        for extra in self.add_dirs:
            argv += ["--add-dir", extra]
        return argv


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def looks_unauthenticated(text: str) -> bool:
    lowered = text.lower()
    return any(hint in lowered for hint in _AUTH_HINTS)


def build_env(settings: Settings) -> dict[str, str]:
    """Environment for claude child processes, with the model/effort pinned last."""
    env = dict(os.environ)
    env.setdefault("TERM", "dumb")
    env.setdefault("NO_COLOR", "1")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("CI", "1")
    env.update({str(k): str(v) for k, v in settings.claude_env.items()})
    for key in list(env):
        upper = key.upper()
        if upper in _MODEL_ENV_EXACT or (upper.startswith(_MODEL_ENV_PREFIX) and upper.endswith("_MODEL")):
            del env[key]
    env.update(
        {
            "ANTHROPIC_MODEL": CLAUDE_MODEL,
            "ANTHROPIC_SMALL_FAST_MODEL": CLAUDE_MODEL,
            "CLAUDE_CODE_SUBAGENT_MODEL": CLAUDE_MODEL,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": CLAUDE_MODEL,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": CLAUDE_MODEL,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": CLAUDE_MODEL,
            "CLAUDE_CODE_EFFORT_LEVEL": CLAUDE_EFFORT,
            "DISABLE_AUTOUPDATER": "1",
        }
    )
    return env


def dependency_status(settings: Settings) -> tuple[bool, str | None]:
    candidate = settings.claude_bin
    if os.path.sep in candidate or (os.path.altsep and os.path.altsep in candidate):
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return True, str(path)
        return False, None
    found = shutil.which(candidate, path=build_env(settings).get("PATH"))
    return (found is not None), found


def _not_authenticated(run_id: str | None = None, stderr: str = "") -> ApiError:
    details: dict[str, Any] = {}
    if run_id:
        details["run_id"] = run_id
    if stderr:
        details["stderr"] = clip(stderr, 2000)
    return ApiError(
        401,
        "claude_not_authenticated",
        "claude has no usable credentials. Run `claude` then /login inside the container, "
        "or set ANTHROPIC_API_KEY / CLAUDE_CODE_OAUTH_TOKEN.",
        details,
    )


async def _spawn(argv: list[str], cwd: Path, settings: Settings, *, stdin: bool) -> asyncio.subprocess.Process:
    kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": str(cwd),
        "env": build_env(settings),
        "limit": settings.max_line_bytes,
    }
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    try:
        return await asyncio.create_subprocess_exec(*argv, **kwargs)
    except FileNotFoundError as exc:
        raise ApiError(
            503,
            "claude_not_installed",
            "The claude CLI is not available inside this container.",
            {"claude_bin": settings.claude_bin},
        ) from exc
    except NotADirectoryError as exc:
        raise ApiError(400, "invalid_workdir", "Working directory does not exist.", {"cwd": str(cwd)}) from exc
    except PermissionError as exc:
        raise ApiError(
            503,
            "claude_not_executable",
            "The claude binary is not executable.",
            {"claude_bin": settings.claude_bin},
        ) from exc


async def _start(run: ClaudeRun, settings: Settings) -> asyncio.subprocess.Process:
    proc = await _spawn(run.to_argv(settings), run.workdir, settings, stdin=True)
    assert proc.stdin is not None
    try:
        proc.stdin.write(run.prompt.encode("utf-8"))
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        with contextlib.suppress(Exception):
            proc.stdin.close()
    return proc


def _parse_json_payload(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if not text:
        return None
    with contextlib.suppress(json.JSONDecodeError):
        payload = json.loads(text)
        if isinstance(payload, dict):
            return payload
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        with contextlib.suppress(json.JSONDecodeError):
            candidate = json.loads(line)
            if isinstance(candidate, dict):
                return candidate
    return None


def _pinned() -> dict[str, str]:
    return {"backend": "claude", "model": CLAUDE_MODEL, "effort": CLAUDE_EFFORT}


# ---------------------------------------------------------------------------
# one-shot execution
# ---------------------------------------------------------------------------


async def run_buffered(
    run: ClaudeRun,
    settings: Settings,
    *,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_id = new_run_id()
    started = time.monotonic()
    proc = await _start(run, settings)

    out_chunks: list[str] = []
    err_chunks: list[str] = []
    out_task = asyncio.create_task(_collect(proc.stdout, out_chunks, settings.max_stdout_bytes))
    err_task = asyncio.create_task(_collect(proc.stderr, err_chunks, settings.max_stderr_bytes))

    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout=run.timeout_seconds + settings.timeout_grace_seconds)
    except TimeoutError:
        timed_out = True
    finally:
        if proc.returncode is None:
            await _terminate(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(out_task, err_task, return_exceptions=True), timeout=10)

    duration = round(time.monotonic() - started, 3)
    raw_text = "".join(out_chunks)
    stdout = strip_ansi(raw_text) if settings.strip_ansi else raw_text
    stderr = "".join(err_chunks)
    exit_code = proc.returncode if proc.returncode is not None else -1

    if timed_out:
        raise ApiError(
            504,
            f"{_ERROR_PREFIX}_timeout",
            "claude did not finish within the allotted time.",
            {"timeout_seconds": run.timeout_seconds, "run_id": run_id},
        )

    envelope = _parse_json_payload(stdout) or {}
    is_error = bool(envelope.get("is_error")) if envelope else exit_code != 0
    response_text = envelope.get("result") if envelope else stdout.strip()
    if (exit_code != 0 or is_error) and looks_unauthenticated(f"{stderr}\n{response_text or ''}"):
        raise _not_authenticated(run_id, stderr)

    ok = exit_code == 0 and not is_error
    return {
        "run_id": run_id,
        **_pinned(),
        "ok": ok,
        "status": "SUCCESS" if ok else "ERROR",
        "exit_code": exit_code,
        "output": clip(stdout, settings.max_stdout_bytes),
        "response": response_text if isinstance(response_text, str) else None,
        "subtype": envelope.get("subtype"),
        "session_id": envelope.get("session_id"),
        "is_error": is_error,
        "total_cost_usd": envelope.get("total_cost_usd"),
        "usage": envelope.get("usage") if isinstance(envelope.get("usage"), dict) else None,
        "num_turns": envelope.get("num_turns"),
        "duration_seconds": duration,
        "claude_duration_ms": envelope.get("duration_ms"),
        "stderr": clip(stderr, 8000) or None,
        "metadata": metadata,
    }


# ---------------------------------------------------------------------------
# streaming execution
# ---------------------------------------------------------------------------


async def iter_stream(
    run: ClaudeRun,
    settings: Settings,
    *,
    metadata: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Yield ``(event_name, payload)`` from ``claude -p --output-format stream-json``.

    Synthetic events: ``run`` (first), ``keepalive``, ``log``, ``stderr``,
    ``error`` and ``end`` (last). Everything else is a verbatim claude event
    named after its ``type`` (``system``, ``assistant``, ``user``, ``result``).
    """
    run_id = new_run_id()
    started = time.monotonic()
    yield (
        "run",
        {
            "run_id": run_id,
            **_pinned(),
            "started_at": utc_now_iso(),
            "workdir": str(run.workdir),
            "session_id": run.session_id,
            "skip_permissions": True,
            "timeout_seconds": run.timeout_seconds,
            "metadata": metadata,
        },
    )

    stderr_lines: list[str] = []
    never = asyncio.Event()  # claude has no interactive login prompt in -p mode
    timed_out = False
    auth_failed = False
    result_payload: dict[str, Any] | None = None

    proc = await _start(run, settings)
    stderr_task = asyncio.create_task(_collect(proc.stderr, stderr_lines, settings.max_stderr_bytes))
    deadline = started + run.timeout_seconds + settings.timeout_grace_seconds

    try:
        while True:
            if time.monotonic() > deadline:
                timed_out = True
                yield (
                    "error",
                    {
                        "code": f"{_ERROR_PREFIX}_timeout",
                        "message": "claude did not finish within the allotted time.",
                        "timeout_seconds": run.timeout_seconds,
                        "run_id": run_id,
                    },
                )
                break
            assert proc.stdout is not None
            kind, raw = await _readline_race(proc.stdout, never, settings.heartbeat_seconds)
            if kind == _TIMEOUT:
                yield ("keepalive", {"ts": utc_now_iso()})
                continue
            if kind == _LINE_ERROR:
                yield ("log", {"stream": "stdout", "line": "[line exceeded buffer limit; skipped]"})
                continue
            if kind in (_EOF, _AUTH) or not raw:
                break

            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if settings.strip_ansi:
                line = strip_ansi(line)
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                payload = None
            if not isinstance(payload, dict):
                yield ("log", {"stream": "stdout", "line": clip(line, 4000)})
                continue

            event = str(payload.get("type") or "message")
            if event == "result":
                result_payload = payload
                if payload.get("is_error") and looks_unauthenticated(str(payload.get("result") or "")):
                    auth_failed = True
            yield (event, payload)
            if event == "result":
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(_drain_quietly(proc.stdout), timeout=settings.timeout_grace_seconds)
                break

        if proc.returncode is None:
            if timed_out:
                await _terminate(proc)
            else:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=min(settings.timeout_grace_seconds, 15.0))
                except TimeoutError:
                    await _terminate(proc)
        exit_code = proc.returncode if proc.returncode is not None else -1
    finally:
        if proc.returncode is None:
            await _terminate(proc)
        with contextlib.suppress(asyncio.CancelledError):
            try:
                await asyncio.wait_for(stderr_task, timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                stderr_task.cancel()

    stderr_text = clip("".join(stderr_lines).strip(), 8000)
    failed = exit_code != 0 or bool(result_payload and result_payload.get("is_error"))
    if not timed_out and (auth_failed or (failed and looks_unauthenticated(stderr_text))):
        err = _not_authenticated(run_id)
        yield ("error", {"code": err.code, "message": err.message, "run_id": run_id})
    elif not timed_out and exit_code != 0:
        yield (
            "error",
            {
                "code": f"{_ERROR_PREFIX}_run_failed",
                "message": "claude exited with a non-zero status.",
                "exit_code": exit_code,
                "run_id": run_id,
            },
        )

    if stderr_text:
        yield ("stderr", {"text": stderr_text})

    yield (
        "end",
        {
            "run_id": run_id,
            **_pinned(),
            "exit_code": exit_code,
            "status": "ERROR" if failed or timed_out else "SUCCESS",
            "session_id": (result_payload or {}).get("session_id"),
            "duration_seconds": round(time.monotonic() - started, 3),
        },
    )


# ---------------------------------------------------------------------------
# auth + introspection
# ---------------------------------------------------------------------------


def auth_status(settings: Settings) -> dict[str, Any]:
    """Never returns secret values, only where credentials come from."""
    api_key = bool(os.environ.get("ANTHROPIC_API_KEY") or settings.claude_env.get("ANTHROPIC_API_KEY"))
    oauth_token = bool(
        os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or settings.claude_env.get("CLAUDE_CODE_OAUTH_TOKEN")
    )
    credentials = settings.claude_home / ".credentials.json"
    cred_present = credentials.is_file()
    source = (
        "ANTHROPIC_API_KEY"
        if api_key
        else "CLAUDE_CODE_OAUTH_TOKEN"
        if oauth_token
        else "credentials_file"
        if cred_present
        else None
    )
    authenticated = source is not None
    return {
        **_pinned(),
        "authenticated": authenticated,
        "source": source,
        "api_key_present": api_key,
        "oauth_token_present": oauth_token,
        "credentials_path": str(credentials),
        "credentials_present": cred_present,
        "claude_home": str(settings.claude_home),
        "claude_home_exists": settings.claude_home.is_dir(),
        "hint": None
        if authenticated
        else (
            "Log in once: `docker compose exec -it api claude` then /login, or set "
            "ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN in .env."
        ),
    }


_version_cache: tuple[float, str | None] | None = None


async def probe_version(settings: Settings, *, refresh: bool = False) -> str | None:
    global _version_cache
    now = time.monotonic()
    if not refresh and _version_cache and now - _version_cache[0] < settings.models_cache_ttl_seconds:
        return _version_cache[1]
    version: str | None = None
    root = settings.resolved_ws_root()
    try:
        proc = await _spawn(
            [settings.claude_bin, "--version"], root if root.is_dir() else Path.cwd(), settings, stdin=False
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=20)
            lines = (out or err).decode("utf-8", "replace").strip().splitlines()
            version = strip_ansi(lines[0]).strip() if lines else None
        except TimeoutError:
            await _terminate(proc)
    except ApiError:
        version = None
    _version_cache = (now, version)
    return version


def clear_caches() -> None:
    global _version_cache
    _version_cache = None


# ---------------------------------------------------------------------------
# safe, tool-less chat (untrusted public input)
# ---------------------------------------------------------------------------

#: Hard server-side timeout for /v1/claude/chat.
CHAT_TIMEOUT_SECONDS = 45


def chat_argv(settings: Settings, system: str) -> list[str]:
    """argv for a tool-less, single-turn completion. Never skips permissions."""
    return [
        settings.claude_bin,
        "-p",
        "--output-format",
        "json",
        "--model",
        CLAUDE_MODEL,
        "--effort",
        CLAUDE_EFFORT,
        "--max-turns",
        "1",
        "--tools",
        "",  # no built-in tools at all
        "--strict-mcp-config",  # no MCP servers (none passed via --mcp-config)
        "--setting-sources",
        "",  # no user/project/local settings
        "--system-prompt",
        system,  # replaces the default system prompt; an argv element, no shell
    ]


def load_command(name: str, settings: Settings) -> str:
    """Body of <commands_dir>/<name>.md, frontmatter stripped, $ARGUMENTS blanked."""
    import re

    if not re.fullmatch(r"[a-z0-9-]{1,64}", name):
        raise ApiError(422, "invalid_command", "Invalid command name.")
    path = Path(settings.claude_commands_dir) / f"{name}.md"
    if not path.is_file():
        raise ApiError(404, "unknown_command", f"No such command: {name}.")
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\A---\r?\n.*?\r?\n---\r?\n?", text, re.S)
    if match:
        text = text[match.end():]
    return text.replace("$ARGUMENTS", "").strip()


async def run_chat(system: str, prompt: str, settings: Settings) -> dict[str, Any]:
    """Run a sandboxed chat completion in an empty temp dir; returns the contract body."""
    import tempfile

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="claude-chat-") as tmp:
        proc = await _spawn(chat_argv(settings, system), Path(tmp), settings, stdin=True)
        out_chunks: list[str] = []
        err_chunks: list[str] = []
        try:
            assert proc.stdin is not None
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
            with contextlib.suppress(Exception):
                proc.stdin.close()
            out_task = asyncio.create_task(_collect(proc.stdout, out_chunks, settings.max_stdout_bytes))
            err_task = asyncio.create_task(_collect(proc.stderr, err_chunks, settings.max_stderr_bytes))
            try:
                await asyncio.wait_for(proc.wait(), timeout=CHAT_TIMEOUT_SECONDS)
            except TimeoutError as exc:
                raise ApiError(504, "claude_timeout", "claude did not answer in time.",
                               {"timeout_seconds": CHAT_TIMEOUT_SECONDS}) from exc
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(out_task, err_task, return_exceptions=True), timeout=5)
        finally:
            if proc.returncode is None:
                await _terminate(proc)

    stdout, stderr = "".join(out_chunks), "".join(err_chunks)
    envelope = _parse_json_payload(strip_ansi(stdout)) or {}
    text = envelope.get("result")
    failed = proc.returncode != 0 or bool(envelope.get("is_error")) or not isinstance(text, str)
    if failed:
        if looks_unauthenticated(f"{stderr}\n{text or ''}"):
            raise ApiError(503, "claude_not_authenticated", "claude has no usable credentials.")
        raise ApiError(503, "claude_run_failed", "claude failed to produce a reply.",
                       {"exit_code": proc.returncode, "subtype": envelope.get("subtype")})
    cost = envelope.get("total_cost_usd")
    return {
        "ok": True,
        "text": text,
        "model": CLAUDE_MODEL,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "cost_usd": float(cost) if isinstance(cost, (int, float)) else None,
    }
