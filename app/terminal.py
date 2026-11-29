"""Long-lived interactive terminal sessions backed by a real pseudo-terminal.

One ``agy`` process lives for the lifetime of a session. Its PTY master is the
single source of truth: HTTP clients write bytes to it, WebSocket clients read
the same bytes, and every viewer sees the same live screen. Nothing is scraped
from a rendered terminal — output is the raw stream.

The POSIX-only bits are imported lazily so the module stays importable on the
Windows development host (where session creation returns 501, like login).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .agy import build_env, dependency_status
from .config import Settings
from .errors import ApiError
from .workspace import resolve_workdir

_TERMINAL_IDENTIFIER = re.compile(r"^[A-Za-z0-9._:/-]+$")
_READ_CHUNK = 65536
_MAX_REPLAY_BYTES = 512 * 1024
_MAX_QUEUE_CHUNKS = 2048


@dataclass(slots=True)
class TerminalSession:
    """One live ``agy`` process attached to a PTY."""

    id: str
    proc: asyncio.subprocess.Process
    master_fd: int
    command: list[str]
    workdir: str
    cols: int
    rows: int
    created_at: float = field(default_factory=time.time)
    replay: bytearray = field(default_factory=bytearray)
    subscribers: set[asyncio.Queue[bytes | None]] = field(default_factory=set)
    task: asyncio.Task[None] | None = None
    bytes_in: int = 0
    bytes_out: int = 0
    dropped_chunks: int = 0
    max_replay_bytes: int = _MAX_REPLAY_BYTES

    @property
    def state(self) -> str:
        return "running" if self.proc.returncode is None else "exited"

    def status(self) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "state": self.state,
            "pid": self.proc.pid,
            "exit_code": self.proc.returncode,
            "cols": self.cols,
            "rows": self.rows,
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
            "subscribers": len(self.subscribers),
            "dropped_chunks": self.dropped_chunks,
            "created_at": datetime.fromtimestamp(self.created_at, UTC).isoformat(timespec="seconds"),
            "command": list(self.command),
            "workdir": self.workdir,
        }


def _publish(session: TerminalSession, chunk: bytes | None) -> None:
    """Fan one PTY chunk out to every viewer without blocking the reader."""
    for queue in tuple(session.subscribers):
        try:
            queue.put_nowait(chunk)
        except asyncio.QueueFull:
            session.dropped_chunks += 1
            # A dropped chunk desynchronises the screen. Close this viewer so
            # it reconnects and rebuilds from the replay buffer.
            queue.clear()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)


async def _pump_add_reader(loop: asyncio.AbstractEventLoop, session: TerminalSession) -> None:
    """Event-driven PTY reads (POSIX)."""
    ready = loop.create_future()

    def on_ready() -> None:
        if ready.done():
            return
        try:
            chunk = os.read(session.master_fd, _READ_CHUNK)
        except OSError:
            chunk = b""
        ready.set_result(chunk)

    loop.add_reader(session.master_fd, on_ready)
    try:
        while True:
            chunk = await ready
            if not chunk:
                _publish(session, None)
                break
            session.bytes_out += len(chunk)
            session.replay.extend(chunk)
            if len(session.replay) > session.max_replay_bytes:
                del session.replay[: len(session.replay) - session.max_replay_bytes]
            _publish(session, chunk)
            ready = loop.create_future()
    finally:
        loop.remove_reader(session.master_fd)


async def _pump_executor(loop: asyncio.AbstractEventLoop, session: TerminalSession) -> None:
    """Fallback for event loops without ``add_reader`` (Windows only)."""
    while True:
        try:
            chunk = await loop.run_in_executor(None, os.read, session.master_fd, _READ_CHUNK)
        except OSError:
            chunk = b""
        if not chunk:
            _publish(session, None)
            break
        session.bytes_out += len(chunk)
        session.replay.extend(chunk)
        if len(session.replay) > session.max_replay_bytes:
            del session.replay[: len(session.replay) - session.max_replay_bytes]
        _publish(session, chunk)


async def _pump(session: TerminalSession) -> None:
    loop = asyncio.get_running_loop()
    if hasattr(loop, "add_reader"):
        await _pump_add_reader(loop, session)
    else:  # pragma: no cover - POSIX is what the container uses
        await _pump_executor(loop, session)


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    if sys.platform == "win32":  # pragma: no cover - creation is 501 there
        if sig == signal.SIGKILL and hasattr(proc, "kill"):
            proc.kill()
        else:
            proc.terminate()
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(proc.pid), sig)


def _identifier(value: str | None, label: str) -> str | None:
    cleaned = (value or "").strip()
    if not cleaned:
        return None
    if not _TERMINAL_IDENTIFIER.fullmatch(cleaned):
        raise ApiError(422, f"invalid_{label}", f"{label} contains unsupported characters.")
    return cleaned


class TerminalManager:
    """Owns every live terminal session for the process lifetime."""

    def __init__(self) -> None:
        self._sessions: dict[str, TerminalSession] = {}
        self._lock = asyncio.Lock()

    def get(self, session_id: str) -> TerminalSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise ApiError(
                404,
                "terminal_session_not_found",
                "Unknown terminal session.",
                {"session_id": session_id},
            )
        return session

    def list(self) -> list[dict[str, Any]]:
        return [session.status() for session in self._sessions.values()]

    def status(self, session_id: str) -> dict[str, Any]:
        return self.get(session_id).status()

    def subscribe(self, session_id: str) -> asyncio.Queue[bytes | None]:
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=_MAX_QUEUE_CHUNKS)
        self.get(session_id).subscribers.add(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue[bytes | None]) -> None:
        with contextlib.suppress(KeyError):
            self.get(session_id).subscribers.discard(queue)

    def replay_bytes(self, session_id: str) -> bytes:
        return bytes(self.get(session_id).replay)

    def write(self, session_id: str, data: bytes) -> int:
        session = self.get(session_id)
        if not data:
            return 0
        if session.proc.returncode is not None:
            raise ApiError(
                409,
                "terminal_session_exited",
                "The terminal process has already exited.",
                {"session_id": session_id},
            )
        try:
            written = os.write(session.master_fd, data)
        except OSError as exc:
            raise ApiError(
                409,
                "terminal_write_failed",
                "Could not write to the terminal.",
                {"session_id": session_id, "error": str(exc)},
            ) from exc
        session.bytes_in += written
        return written

    def resize(self, session_id: str, cols: int, rows: int) -> None:
        session = self.get(session_id)
        if sys.platform == "win32":  # pragma: no cover - creation is 501 there
            raise ApiError(501, "terminal_unsupported", "PTY resize needs POSIX.")
        import fcntl
        import struct
        import termios

        try:
            fcntl.ioctl(session.master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError as exc:
            raise ApiError(
                409,
                "terminal_resize_failed",
                "Could not resize the terminal.",
                {"session_id": session_id, "error": str(exc)},
            ) from exc
        session.cols = cols
        session.rows = rows

    async def create(
        self,
        settings: Settings,
        *,
        workdir: str | None = None,
        cols: int = 120,
        rows: int = 36,
        model: str | None = None,
        agent: str | None = None,
        mode: str | None = None,
    ) -> TerminalSession:
        binary_ok, _ = dependency_status(settings)
        if not binary_ok:
            raise ApiError(
                503,
                "agy_not_installed",
                "The agy CLI is not available inside this container.",
                {"agy_bin": settings.agy_bin},
            )
        if sys.platform == "win32":
            raise ApiError(
                501,
                "terminal_unsupported",
                "Interactive terminals need a POSIX pseudo-terminal. Run the API in Docker (or WSL).",
            )

        import fcntl
        import pty
        import struct
        import termios

        resolved = resolve_workdir(workdir, settings)
        command = [settings.agy_bin, "--dangerously-skip-permissions"]
        if model := _identifier(model, "model"):
            command += ["--model", model]
        if agent := _identifier(agent, "agent"):
            command += ["--agent", agent]
        if mode := _identifier(mode, "mode"):
            command += ["--mode", mode]

        async with self._lock:
            if len(self._sessions) >= settings.max_terminal_sessions:
                raise ApiError(
                    429,
                    "terminal_limit_reached",
                    "Too many live terminal sessions. Close one first.",
                    {"max_terminal_sessions": settings.max_terminal_sessions},
                )

            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                env = build_env(settings)
                # build_env targets headless runs (TERM=dumb, NO_COLOR=1). The
                # interactive TUI needs a real terminal type and colours.
                env["TERM"] = "xterm-256color"
                env["COLORTERM"] = "truecolor"
                env.pop("NO_COLOR", None)
                env.pop("CI", None)
                proc = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    cwd=str(resolved),
                    env=env,
                    close_fds=True,
                    start_new_session=True,
                )
            except Exception as exc:
                with contextlib.suppress(OSError):
                    os.close(master)
                raise ApiError(
                    502,
                    "terminal_spawn_failed",
                    f"Could not start `{settings.agy_bin}`.",
                    {"error": str(exc)},
                ) from exc
            finally:
                with contextlib.suppress(OSError):
                    os.close(slave)

            session = TerminalSession(
                id=f"term_{uuid.uuid4().hex[:16]}",
                proc=proc,
                master_fd=master,
                command=command,
                workdir=str(resolved),
                cols=cols,
                rows=rows,
                max_replay_bytes=settings.terminal_scrollback_kb * 1024,
            )
            session.task = asyncio.create_task(_pump(session), name=f"pty-pump-{session.id}")
            self._sessions[session.id] = session
            return session

    async def delete(self, session_id: str) -> None:
        session = self.get(session_id)
        del self._sessions[session_id]
        await self._close(session)

    async def shutdown(self) -> None:
        for session in list(self._sessions.values()):
            del self._sessions[session.id]
            await self._close(session)

    async def _close(self, session: TerminalSession) -> None:
        if session.proc.returncode is None:
            with contextlib.suppress(Exception):
                _signal_group(session.proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(session.proc.wait(), timeout=5)
            except TimeoutError:
                with contextlib.suppress(Exception):
                    _signal_group(session.proc, signal.SIGKILL)
                with contextlib.suppress(TimeoutError):
                    await session.proc.wait()
        if session.task is not None and not session.task.done():
            session.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session.task
        with contextlib.suppress(OSError):
            os.close(session.master_fd)


terminal_manager = TerminalManager()
