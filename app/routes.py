"""HTTP routes."""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import secrets
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from . import agy
from .agy import AgyRun
from .auth import require_token
from .config import Settings, get_settings
from .errors import ApiError
from .login import login_manager
from .models import (
    AgentsResponse,
    AuthStatus,
    InfoResponse,
    LoginCompleteRequest,
    LoginCompleteResponse,
    LoginStartResponse,
    LoginStatusResponse,
    ModelsResponse,
    RunRequest,
    RunResult,
    StreamFormat,
    TerminalActionResponse,
    TerminalCreateRequest,
    TerminalInputRequest,
    TerminalListResponse,
    TerminalResizeRequest,
    TerminalSessionResponse,
    TerminalStatusResponse,
)
from .terminal import terminal_manager
from .workspace import resolve_add_dirs, resolve_workdir

logger = logging.getLogger("groot.routes")

router = APIRouter()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _semaphore(request: Request) -> asyncio.Semaphore:
    sem = getattr(request.app.state, "sem", None)
    if sem is None:  # pragma: no cover - lifespan normally creates it
        sem = asyncio.Semaphore(get_settings().max_concurrency)
        request.app.state.sem = sem
    return sem


def _busy(settings: Settings) -> ApiError:
    return ApiError(
        429,
        "server_busy",
        "All agy worker slots are busy. Retry shortly.",
        {"max_concurrency": settings.max_concurrency},
        headers={"Retry-After": "5"},
    )


async def _acquire_slot(sem: asyncio.Semaphore, settings: Settings) -> None:
    if not sem.locked():
        await sem.acquire()
        return
    if settings.queue_wait_seconds <= 0:
        raise _busy(settings)
    try:
        await asyncio.wait_for(sem.acquire(), timeout=settings.queue_wait_seconds)
    except TimeoutError as exc:
        raise _busy(settings) from exc


def _validate_prompt(prompt: str, settings: Settings) -> None:
    if len(prompt) > settings.max_prompt_chars:
        raise ApiError(
            413,
            "prompt_too_large",
            "Prompt exceeds MAX_PROMPT_CHARS.",
            {"length": len(prompt), "max_prompt_chars": settings.max_prompt_chars},
        )
    if not prompt.strip():
        raise ApiError(422, "empty_prompt", "Prompt must contain non-whitespace characters.")


def _resolve_timeout(requested: int | None, settings: Settings) -> int:
    timeout = requested if requested is not None else settings.default_timeout_seconds
    if timeout > settings.max_timeout_seconds:
        raise ApiError(
            422,
            "timeout_too_large",
            "Requested timeout exceeds MAX_TIMEOUT_SECONDS.",
            {"requested": timeout, "max_timeout_seconds": settings.max_timeout_seconds},
        )
    return timeout


def _build_run(payload: RunRequest, settings: Settings, *, stream: bool) -> AgyRun:
    _validate_prompt(payload.prompt, settings)
    workdir = resolve_workdir(payload.workdir, settings)
    add_dirs = resolve_add_dirs(payload.add_dirs, settings)
    try:
        schema = payload.resolved_json_schema()
    except ValueError as exc:
        raise ApiError(422, "invalid_json_schema", str(exc)) from exc
    return AgyRun(
        prompt=payload.prompt,
        workdir=workdir,
        output_format="stream-json" if stream else payload.output_format,
        model=payload.model,
        effort=payload.effort,
        agent=payload.agent,
        conversation_id=payload.conversation_id,
        continue_conversation=payload.continue_conversation,
        json_schema=schema,
        skip_permissions=payload.skip_permissions,
        timeout_seconds=_resolve_timeout(payload.timeout_seconds, settings),
        add_dirs=tuple(add_dirs),
    )


def _encode(name: str, data: dict[str, Any], seq: int, fmt: StreamFormat) -> str:
    if fmt == "sse":
        if name == "keepalive":
            return ": keepalive\n\n"
        body = json.dumps(data, separators=(",", ":"), default=str)
        return f"id: {seq}\nevent: {name}\ndata: {body}\n\n"
    line = json.dumps({"seq": seq, "event": name, "payload": data}, separators=(",", ":"), default=str)
    return line + "\n"


# ---------------------------------------------------------------------------
# liveness / readiness
# ---------------------------------------------------------------------------


@router.get("/healthz", summary="Liveness probe")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", summary="Readiness probe (503 until agy is installed and logged in)")
async def readyz(settings: Settings = Depends(get_settings)) -> JSONResponse:
    binary_ok, binary_path = agy.dependency_status(settings)
    root = settings.resolved_ws_root()
    auth = agy.auth_status(settings)
    checks = {
        "agy_binary": {"ok": binary_ok, "path": binary_path or settings.agy_bin},
        "workspace": {"ok": root.is_dir(), "path": str(root)},
        "credentials": {"ok": auth.authenticated, "path": auth.token_path},
    }
    ready = all(check["ok"] for check in checks.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "degraded", "ready": ready, "checks": checks},
    )


# ---------------------------------------------------------------------------
# introspection
# ---------------------------------------------------------------------------


@router.get("/v1/info", response_model=InfoResponse, dependencies=[Depends(require_token)])
async def info(settings: Settings = Depends(get_settings)) -> InfoResponse:
    binary_ok, _ = agy.dependency_status(settings)
    version = await agy.probe_version(settings) if binary_ok else None
    auth = agy.auth_status(settings)
    from . import __version__

    return InfoResponse(
        service="groot-agy-api",
        version=__version__,
        agy_bin=settings.agy_bin,
        agy_version=version,
        workspace_root=str(settings.resolved_ws_root()),
        default_workdir=settings.default_workdir,
        max_concurrency=settings.max_concurrency,
        auth_required=settings.auth_required,
        authenticated=auth.authenticated,
        keyring_expected=False,
    )


@router.get("/v1/auth/status", response_model=AuthStatus, dependencies=[Depends(require_token)])
async def auth_status(settings: Settings = Depends(get_settings)) -> AuthStatus:
    """Report whether agy has usable credentials. Token contents are never returned."""
    return agy.auth_status(settings)


@router.post(
    "/v1/auth/login",
    response_model=LoginStartResponse,
    dependencies=[Depends(require_token)],
    summary="Start agy login and return the OAuth URL",
)
async def start_login(
    force: bool = Query(default=False, description="Cancel an existing login and generate a fresh URL."),
    settings: Settings = Depends(get_settings),
) -> LoginStartResponse:
    """Drive the agy TUI through a PTY and hand back its authorisation URL.

    The CLI process stays alive so the code you approve can still be exchanged
    (its PKCE verifier is in memory). Submit that code to the complete route.
    """
    session = await login_manager.start(settings, force=force)
    return LoginStartResponse(
        session_id=session.id,
        login_url=session.login_url or "",
        expires_at=session.expires_at(),
        instructions=(
            "Open login_url in your browser, approve access, copy the authorization code, "
            "then POST it to /v1/auth/login/{session_id}/complete."
        ),
    )


@router.get(
    "/v1/auth/login/{session_id}",
    response_model=LoginStatusResponse,
    dependencies=[Depends(require_token)],
    summary="Check the state of a login session",
)
async def login_status(
    session_id: str,
    settings: Settings = Depends(get_settings),
) -> LoginStatusResponse:
    return LoginStatusResponse(**login_manager.status(session_id, settings))


@router.post(
    "/v1/auth/login/{session_id}/complete",
    response_model=LoginCompleteResponse,
    dependencies=[Depends(require_token)],
    summary="Submit the authorization code from the browser",
)
async def complete_login(
    session_id: str,
    payload: LoginCompleteRequest,
    settings: Settings = Depends(get_settings),
) -> LoginCompleteResponse:
    return LoginCompleteResponse(**await login_manager.complete(session_id, payload.code, settings))


@router.delete(
    "/v1/auth/login/{session_id}",
    dependencies=[Depends(require_token)],
    summary="Cancel a pending login session",
)
async def cancel_login(session_id: str) -> dict[str, str]:
    await login_manager.cancel(session_id)
    return {"session_id": session_id, "state": "cancelled"}


@router.get("/v1/models", response_model=ModelsResponse, dependencies=[Depends(require_token)])
async def models(settings: Settings = Depends(get_settings)) -> ModelsResponse:
    entries, cached, raw = await agy.list_models(settings)
    return ModelsResponse(models=entries, cached=cached, raw=None if entries else raw)


@router.get("/v1/agents", response_model=AgentsResponse, dependencies=[Depends(require_token)])
async def agents(settings: Settings = Depends(get_settings)) -> AgentsResponse:
    entries, cached, raw = await agy.list_agents(settings)
    return AgentsResponse(agents=entries, cached=cached, raw=None if entries else raw)


# ---------------------------------------------------------------------------
# persistent interactive terminal
# ---------------------------------------------------------------------------


def _terminal_session_response(session: Any) -> TerminalSessionResponse:
    status = session.status()
    sid = status["session_id"]
    return TerminalSessionResponse(
        session_id=sid,
        state=status["state"],
        pid=status["pid"],
        created_at=status["created_at"],
        workdir=status["workdir"],
        command=status["command"],
        cols=status["cols"],
        rows=status["rows"],
        websocket_path=f"/v1/terminal/{sid}/ws",
        input_path=f"/v1/terminal/{sid}/input",
        status_path=f"/v1/terminal/sessions/{sid}",
    )


@router.post(
    "/v1/terminal/sessions",
    response_model=TerminalSessionResponse,
    dependencies=[Depends(require_token)],
    summary="Start a persistent agy terminal on a PTY",
    description=(
        "Agy runs with --dangerously-skip-permissions. "
        "Anyone who can write to this session has shell-level access."
    ),
)
async def create_terminal(
    payload: TerminalCreateRequest,
    settings: Settings = Depends(get_settings),
) -> TerminalSessionResponse:
    session = await terminal_manager.create(
        settings,
        workdir=payload.workdir,
        cols=payload.cols,
        rows=payload.rows,
        model=payload.model,
        agent=payload.agent,
        mode=payload.mode,
    )
    logger.info("terminal created session=%s pid=%s", session.id, session.proc.pid)
    return _terminal_session_response(session)


@router.get(
    "/v1/terminal/sessions",
    response_model=TerminalListResponse,
    dependencies=[Depends(require_token)],
    summary="List live terminal sessions",
)
async def list_terminals() -> TerminalListResponse:
    return TerminalListResponse(sessions=[TerminalStatusResponse(**item) for item in terminal_manager.list()])


@router.get(
    "/v1/terminal/sessions/{session_id}",
    response_model=TerminalStatusResponse,
    dependencies=[Depends(require_token)],
    summary="Inspect one terminal session",
)
async def terminal_status(session_id: str) -> TerminalStatusResponse:
    return TerminalStatusResponse(**terminal_manager.status(session_id))


@router.post(
    "/v1/terminal/{session_id}/input",
    response_model=TerminalActionResponse,
    dependencies=[Depends(require_token)],
    summary="Write bytes into the terminal",
)
async def terminal_input(session_id: str, payload: TerminalInputRequest) -> TerminalActionResponse:
    written = terminal_manager.write(session_id, payload.data.encode("utf-8"))
    return TerminalActionResponse(session_id=session_id, bytes_written=written)


@router.post(
    "/v1/terminal/{session_id}/resize",
    response_model=TerminalActionResponse,
    dependencies=[Depends(require_token)],
    summary="Resize the terminal (sends SIGWINCH to agy)",
)
async def terminal_resize(session_id: str, payload: TerminalResizeRequest) -> TerminalActionResponse:
    terminal_manager.resize(session_id, payload.cols, payload.rows)
    return TerminalActionResponse(
        session_id=session_id, cols=payload.cols, rows=payload.rows, bytes_written=None
    )


@router.delete(
    "/v1/terminal/{session_id}",
    response_model=TerminalActionResponse,
    dependencies=[Depends(require_token)],
    summary="Terminate a terminal session",
)
async def terminal_delete(session_id: str) -> TerminalActionResponse:
    await terminal_manager.delete(session_id)
    return TerminalActionResponse(session_id=session_id, ok=True)


async def _websocket_authorized(websocket: WebSocket) -> bool:
    """Browsers cannot set Authorization on a WebSocket, so allow `?token=`."""
    expected = get_settings().api_bearer_token.strip()
    if not expected:
        return True
    supplied = websocket.query_params.get("token")
    if not supplied:
        scheme, _, value = websocket.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            supplied = value.strip()
    if supplied and secrets.compare_digest(supplied, expected):
        return True
    await websocket.close(code=4401, reason="Unauthorized")
    return False


@router.websocket("/v1/terminal/{session_id}/ws")
async def terminal_stream(websocket: WebSocket, session_id: str) -> None:
    """Stream raw PTY output and accept raw keystrokes from the browser."""
    if not await _websocket_authorized(websocket):
        return
    try:
        terminal_manager.get(session_id)  # fail before accepting the socket
    except ApiError:
        await websocket.close(code=4404, reason="Unknown terminal session")
        return

    # Snapshot and subscribe without an await between them: no chunk can be
    # missed or duplicated at the boundary.
    replay = terminal_manager.replay_bytes(session_id)
    queue = terminal_manager.subscribe(session_id)
    await websocket.accept()

    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    async def send_loop() -> None:
        if replay:
            await websocket.send_text(decoder.decode(replay))
        while True:
            chunk = await queue.get()
            if chunk is None:
                await websocket.close(code=1000, reason="Terminal ended or buffer overflowed")
                return
            text = decoder.decode(chunk)
            if text:
                await websocket.send_text(text)

    async def receive_loop() -> None:
        while True:
            message = await websocket.receive_text()
            terminal_manager.write(session_id, message.encode("utf-8"))

    send_task = asyncio.create_task(send_loop(), name=f"terminal-send-{session_id}")
    receive_task = asyncio.create_task(receive_loop(), name=f"terminal-recv-{session_id}")
    try:
        done, pending = await asyncio.wait(
            (send_task, receive_task), return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            if not task.cancelled():
                exc = task.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    logger.warning("terminal stream ended session=%s error=%s", session_id, exc)
    finally:
        terminal_manager.unsubscribe(session_id, queue)


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------


@router.post(
    "/v1/runs",
    response_model=RunResult,
    dependencies=[Depends(require_token)],
    summary="Run a prompt and wait for the full answer",
)
async def create_run(
    payload: RunRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
) -> RunResult:
    run = _build_run(payload, settings, stream=False)
    sem = _semaphore(request)
    await _acquire_slot(sem, settings)
    try:
        logger.info(
            "run start workdir=%s model=%s agent=%s timeout=%ss",
            run.workdir,
            run.model,
            run.agent,
            run.timeout_seconds,
        )
        result = await agy.run_buffered(run, settings, metadata=payload.metadata)
    finally:
        sem.release()
    logger.info(
        "run done run_id=%s ok=%s exit=%s in %.2fs",
        result["run_id"],
        result["ok"],
        result["exit_code"],
        result["duration_seconds"],
    )
    return RunResult(**result)


@router.post(
    "/v1/runs/stream",
    dependencies=[Depends(require_token)],
    summary="Run a prompt and stream events (SSE or NDJSON)",
    response_class=StreamingResponse,
)
async def stream_run(
    payload: RunRequest,
    request: Request,
    format: StreamFormat = Query(default="sse", description="`sse` (default) or `ndjson`."),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    run = _build_run(payload, settings, stream=True)

    binary_ok, _ = agy.dependency_status(settings)
    if not binary_ok:
        raise ApiError(
            503,
            "agy_not_installed",
            "The agy CLI is not available inside this container.",
            {"agy_bin": settings.agy_bin},
        )

    sem = _semaphore(request)
    await _acquire_slot(sem, settings)

    async def event_source():
        seq = 0
        released = False
        try:
            async for name, data in agy.iter_stream(run, settings, metadata=payload.metadata):
                seq += 1
                yield _encode(name, data, seq, format)
        except ApiError as exc:
            seq += 1
            yield _encode(
                "error",
                {"code": exc.code, "message": exc.message, "details": exc.details},
                seq,
                format,
            )
        except asyncio.CancelledError:
            # Client disconnected; iter_stream already terminated the process.
            raise
        except Exception:
            logger.exception("unexpected streaming failure")
            seq += 1
            yield _encode(
                "error",
                {"code": "internal_error", "message": "Unexpected server error while streaming."},
                seq,
                format,
            )
        finally:
            if not released:
                released = True
                sem.release()

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
    }
    media_type = "text/event-stream" if format == "sse" else "application/x-ndjson"
    try:
        return StreamingResponse(event_source(), media_type=media_type, headers=headers)
    except BaseException:
        sem.release()
        raise
