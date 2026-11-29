"""Headless-friendly driver for the interactive ``agy`` OAuth login.

``agy`` only prints its authorisation URL inside its full-screen TUI, so a
plain ``agy -p`` prints just ``authentication required``. We give the CLI a
pseudo-terminal instead, scrape the URL out of the rendered screen, and keep
the process alive until the caller submits the code. That last part matters:
the URL carries a PKCE challenge whose verifier lives only in that process.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .agy import build_env, clear_caches, strip_ansi
from .config import Settings
from .errors import ApiError

_LOGIN_URL_RE = re.compile(r"https://accounts\.google\.com/o/oauth2/auth[^\s\x1b]*")
_SELECT_PROMPT = "Select login method"
_CODE_PROMPT = "authorization code"
_ERROR_HINTS = (
    "got an error",
    "token exchange failed",
    "invalid_grant",
    "authentication failed",
    "authentication interrupted",
)

_SESSION_TTL_SECONDS = 600
_SELECT_TIMEOUT_SECONDS = 12
_URL_TIMEOUT_SECONDS = 30
_EXCHANGE_TIMEOUT_SECONDS = 90


@dataclass(slots=True)
class LoginSession:
    """One live ``agy`` login process attached to a PTY."""

    id: str
    proc: asyncio.subprocess.Process
    master_fd: int
    created_at: float = field(default_factory=time.monotonic)
    state: str = "starting"
    login_url: str | None = None
    output: bytearray = field(default_factory=bytearray)
    updated: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    error: str | None = None

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created_at > _SESSION_TTL_SECONDS

    def text(self) -> str:
        return strip_ansi(bytes(self.output).decode("utf-8", "replace"))

    def expires_at(self) -> str:
        return datetime.fromtimestamp(
            time.time() + max(0, _SESSION_TTL_SECONDS - (time.monotonic() - self.created_at)), UTC
        ).isoformat(timespec="seconds")


def _extract_login_url(output: bytearray) -> str | None:
    """Recover the full URL from a TUI that hard-wraps long lines."""
    text = strip_ansi(bytes(output).decode("utf-8", "replace"))
    matches = list(_LOGIN_URL_RE.finditer(text))
    if not matches:
        return None

    for match in reversed(matches):
        url = match.group(0)
        lines = text[match.end() :].splitlines()
        for index, line in enumerate(lines):
            fragment = line.strip()
            if index == 0 and not fragment:
                # URL ended at the wrap boundary; the rest is on the next line.
                continue
            if not fragment or any(char.isspace() for char in fragment):
                break
            if fragment.startswith(("shift", "Press")) or _CODE_PROMPT in fragment:
                break
            url += fragment
        if "state=" in url and "code_challenge=" in url:
            return url
    return matches[-1].group(0)


async def _pump(session: LoginSession) -> None:
    """Copy PTY output into the session buffer until the child closes it."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            chunk = await loop.run_in_executor(None, os.read, session.master_fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        session.output.extend(chunk)
        session.updated.set()


async def _wait_until(
    session: LoginSession,
    predicate: Callable[[], bool],
    timeout: float,
) -> bool:
    """Wait for ``predicate``, new PTY output, child exit, or ``timeout``."""
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if session.proc.returncode is not None:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return predicate()
        session.updated.clear()
        try:
            await asyncio.wait_for(session.updated.wait(), timeout=remaining)
        except TimeoutError:
            return predicate()


def _tail(session: LoginSession, limit: int = 600) -> str:
    text = session.text().strip()
    return text[-limit:] if len(text) > limit else text


class LoginManager:
    """Owns all in-flight login sessions for the process lifetime."""

    def __init__(self) -> None:
        self._sessions: dict[str, LoginSession] = {}
        self._lock = asyncio.Lock()

    async def start(self, settings: Settings, *, force: bool = False) -> LoginSession:
        """Spawn ``agy``, select Google OAuth and return its authorisation URL."""
        if settings.token_path.is_file():
            raise ApiError(
                409,
                "already_authenticated",
                "agy already has credentials; login is not needed.",
                {"token_path": str(settings.token_path)},
            )

        async with self._lock:
            active = next(
                (
                    item
                    for item in self._sessions.values()
                    if item.state in {"starting", "awaiting_code", "exchanging"}
                ),
                None,
            )
            if active is not None and not active.expired and not force:
                return active
            if active is not None:
                await self._close(active)

            session = await self._spawn(settings)
            self._sessions[session.id] = session

        try:
            shown_prompt = await _wait_until(
                session, lambda: _SELECT_PROMPT in session.text(), _SELECT_TIMEOUT_SECONDS
            )
            if not shown_prompt:
                raise ApiError(
                    504,
                    "login_prompt_timeout",
                    "agy did not show the login method prompt.",
                    {"output": _tail(session)},
                )

            self._write(session, b"\r")  # accept the default option: Google OAuth

            url_ready = await _wait_until(
                session,
                lambda: bool(_extract_login_url(session.output)) and _CODE_PROMPT in session.text(),
                _URL_TIMEOUT_SECONDS,
            )
            if not url_ready or not (url := _extract_login_url(session.output)):
                raise ApiError(
                    504,
                    "login_url_timeout",
                    "agy did not print an authorisation URL.",
                    {"output": _tail(session)},
                )

            session.login_url = url
            session.state = "awaiting_code"
            return session
        except BaseException:
            await self._close(session)
            session.state = "failed"
            raise

    async def complete(self, session_id: str, code: str, settings: Settings) -> dict[str, Any]:
        """Submit an authorisation code to the waiting ``agy`` process."""
        session = self._require(session_id)
        cleaned = code.strip()
        if not cleaned:
            raise ApiError(422, "empty_code", "Authorization code must not be empty.")
        if any(char in cleaned for char in "\r\n"):
            raise ApiError(422, "invalid_code", "Authorization code must be a single line.")
        if session.state != "awaiting_code" or session.login_url is None:
            raise ApiError(
                409,
                "login_not_awaiting_code",
                f"Login session is '{session.state}', not awaiting a code.",
                {"session_id": session_id},
            )

        self._write(session, cleaned.encode("utf-8") + b"\r")
        session.state = "exchanging"

        def failed() -> bool:
            lowered = session.text().lower()
            return any(hint in lowered for hint in _ERROR_HINTS)

        ok = await _wait_until(session, lambda: settings.token_path.is_file(), _EXCHANGE_TIMEOUT_SECONDS)
        if not ok:
            detail = "agy rejected the code" if failed() else "agy did not confirm the login"
            session.state = "failed"
            session.error = detail
            raise ApiError(
                401 if failed() else 504,
                "login_failed" if failed() else "login_timeout",
                f"{detail}. Check the code and try again with a new login URL.",
                {"session_id": session_id, "output": _tail(session)},
            )

        session.state = "completed"
        await self._close(session)
        clear_caches()
        return {
            "session_id": session_id,
            "authenticated": True,
            "token_path": str(settings.token_path),
            "message": "Logged in. Credentials are stored in the shared agy home volume.",
        }

    def status(self, session_id: str, settings: Settings) -> dict[str, Any]:
        session = self._require(session_id)
        return {
            "session_id": session.id,
            "state": session.state,
            "login_url": session.login_url,
            "authenticated": settings.token_path.is_file(),
            "expires_at": session.expires_at(),
            "error": session.error,
        }

    async def cancel(self, session_id: str) -> None:
        session = self._require(session_id)
        await self._close(session)
        session.state = "cancelled"

    async def shutdown(self) -> None:
        for session in list(self._sessions.values()):
            await self._close(session)

    def _require(self, session_id: str) -> LoginSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise ApiError(
                404,
                "login_session_not_found",
                "Unknown or expired login session.",
                {"session_id": session_id},
            )
        if session.expired and session.state not in {"completed", "failed", "cancelled"}:
            session.state = "expired"
            with contextlib.suppress(OSError):
                os.close(session.master_fd)
            raise ApiError(
                410,
                "login_session_expired",
                "Login session expired. Start a new login.",
                {"session_id": session_id},
            )
        return session

    def _write(self, session: LoginSession, data: bytes) -> None:
        try:
            os.write(session.master_fd, data)
        except OSError as exc:
            raise ApiError(
                409,
                "login_session_closed",
                "The agy login process is no longer available.",
                {"session_id": session.id},
            ) from exc

    async def _spawn(self, settings: Settings) -> LoginSession:
        if sys.platform == "win32":
            raise ApiError(
                501,
                "login_unsupported",
                "OAuth login needs a POSIX pseudo-terminal. Run the API in Docker (or WSL).",
            )

        import fcntl
        import pty
        import struct
        import termios

        master, slave = pty.openpty()
        try:
            # A wide terminal stops the TUI from wrapping the (long) OAuth URL.
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 60, 2000, 0, 0))
            proc = await asyncio.create_subprocess_exec(
                settings.agy_bin,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=build_env(settings),
                close_fds=True,
            )
        except Exception as exc:
            os.close(master)
            raise ApiError(
                502, "login_spawn_failed", f"Could not start `{settings.agy_bin}`.", {"error": str(exc)}
            ) from exc
        finally:
            os.close(slave)

        session = LoginSession(
            id=f"login_{uuid.uuid4().hex[:16]}",
            proc=proc,
            master_fd=master,
        )
        session.task = asyncio.create_task(_pump(session))
        return session

    async def _close(self, session: LoginSession) -> None:
        if session.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                session.proc.terminate()
            try:
                await asyncio.wait_for(session.proc.wait(), timeout=5)
            except (TimeoutError, ProcessLookupError):
                with contextlib.suppress(ProcessLookupError):
                    session.proc.kill()
                with contextlib.suppress(TimeoutError):
                    await session.proc.wait()
        with contextlib.suppress(OSError):
            os.close(session.master_fd)
        if session.task is not None and not session.task.done():
            session.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session.task


login_manager = LoginManager()
