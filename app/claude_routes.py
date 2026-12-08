"""HTTP routes for the Claude Code backend (``/v1/claude/...``).

Shares the worker semaphore, prompt/timeout validation and stream encoding
with the agy routes, so both backends count against ``MAX_CONCURRENCY``.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from . import claude
from .auth import require_token
from .claude import ClaudeRun
from .config import Settings, get_settings
from .errors import ApiError
from .models import ClaudeAuthStatus, ClaudeChatRequest, ClaudeChatResponse, ClaudeInfoResponse, ClaudeRunRequest, ClaudeRunResult, StreamFormat
from .routes import _acquire_slot, _busy, _encode, _resolve_timeout, _semaphore, _validate_prompt
from .workspace import resolve_add_dirs, resolve_workdir

logger = logging.getLogger("groot.claude_routes")

router = APIRouter(prefix="/v1/claude", tags=["claude"])


def _build_run(payload: ClaudeRunRequest, settings: Settings, *, stream: bool) -> ClaudeRun:
    # The request model already rejects any other value; this is belt and braces.
    if payload.model != claude.CLAUDE_MODEL or payload.effort != claude.CLAUDE_EFFORT:
        raise ApiError(422, "model_not_allowed", "The claude backend model and effort are pinned.")
    _validate_prompt(payload.prompt, settings)
    return ClaudeRun(
        prompt=payload.prompt,
        workdir=resolve_workdir(payload.workdir, settings),
        output_format="stream-json" if stream else "json",
        session_id=payload.session_id,
        continue_conversation=payload.continue_conversation,
        max_turns=payload.max_turns,
        timeout_seconds=_resolve_timeout(payload.timeout_seconds, settings),
        add_dirs=tuple(resolve_add_dirs(payload.add_dirs, settings)),
    )


async def acquire_fast(request: Request, settings: Settings) -> asyncio.Semaphore:
    """Take a worker slot, failing fast (429) instead of queueing more than ~1s."""
    sem = _semaphore(request)
    if sem.locked():
        try:
            await asyncio.wait_for(sem.acquire(), timeout=max(0.01, min(settings.queue_wait_seconds, 1.0)))
        except TimeoutError as exc:
            raise _busy(settings) from exc
    else:
        await sem.acquire()
    return sem


@router.get("/info", response_model=ClaudeInfoResponse, dependencies=[Depends(require_token)])
async def claude_info(settings: Settings = Depends(get_settings)) -> ClaudeInfoResponse:
    installed, _ = claude.dependency_status(settings)
    version = await claude.probe_version(settings) if installed else None
    return ClaudeInfoResponse(
        model=claude.CLAUDE_MODEL,
        effort=claude.CLAUDE_EFFORT,
        version=version,
        bin=settings.claude_bin,
        installed=installed,
    )


@router.get("/auth/status", response_model=ClaudeAuthStatus, dependencies=[Depends(require_token)])
async def claude_auth_status(settings: Settings = Depends(get_settings)) -> ClaudeAuthStatus:
    """Report where claude credentials come from. Secret values are never returned."""
    return ClaudeAuthStatus(**claude.auth_status(settings))


@router.post(
    "/runs",
    response_model=ClaudeRunResult,
    dependencies=[Depends(require_token)],
    summary="Run a prompt on Claude Code (claude-haiku-5-5, effort low) and wait",
)
async def create_claude_run(
    payload: ClaudeRunRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
) -> ClaudeRunResult:
    run = _build_run(payload, settings, stream=False)
    sem = _semaphore(request)
    await _acquire_slot(sem, settings)
    try:
        logger.info("claude run start workdir=%s model=%s timeout=%ss", run.workdir, run.model, run.timeout_seconds)
        result = await claude.run_buffered(run, settings, metadata=payload.metadata)
    finally:
        sem.release()
    logger.info("claude run done run_id=%s ok=%s exit=%s", result["run_id"], result["ok"], result["exit_code"])
    return ClaudeRunResult(**result)


@router.post(
    "/runs/stream",
    dependencies=[Depends(require_token)],
    summary="Run a prompt on Claude Code and stream events (SSE or NDJSON)",
    response_class=StreamingResponse,
)
async def stream_claude_run(
    payload: ClaudeRunRequest,
    request: Request,
    format: StreamFormat = Query(default="sse", description="`sse` (default) or `ndjson`."),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    run = _build_run(payload, settings, stream=True)
    installed, _ = claude.dependency_status(settings)
    if not installed:
        raise ApiError(
            503,
            "claude_not_installed",
            "The claude CLI is not available inside this container.",
            {"claude_bin": settings.claude_bin},
        )

    sem = _semaphore(request)
    await _acquire_slot(sem, settings)

    async def event_source():
        seq = 0
        try:
            async for name, data in claude.iter_stream(run, settings, metadata=payload.metadata):
                seq += 1
                yield _encode(name, data, seq, format)
        except ApiError as exc:
            seq += 1
            yield _encode("error", {"code": exc.code, "message": exc.message, "details": exc.details}, seq, format)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("unexpected claude streaming failure")
            seq += 1
            yield _encode(
                "error",
                {"code": "internal_error", "message": "Unexpected server error while streaming."},
                seq,
                format,
            )
        finally:
            sem.release()

    headers = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}
    media_type = "text/event-stream" if format == "sse" else "application/x-ndjson"
    try:
        return StreamingResponse(event_source(), media_type=media_type, headers=headers)
    except BaseException:
        sem.release()
        raise


@router.post(
    "/chat",
    response_model=ClaudeChatResponse,
    dependencies=[Depends(require_token)],
    summary="Tool-less single-turn chat for untrusted input (claude-haiku-5-5, effort low)",
)
async def claude_chat(
    payload: ClaudeChatRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
) -> ClaudeChatResponse:
    sem = await acquire_fast(request, settings)
    try:
        system = payload.system if payload.command is None else claude.load_command(payload.command, settings)
        result = await claude.run_chat(system, payload.prompt, settings)
    finally:
        sem.release()
    return ClaudeChatResponse(**result, command=payload.command)


@router.get("/commands/{name}", dependencies=[Depends(require_token)], summary="Fetch a persona command body")
async def get_claude_command(name: str, settings: Settings = Depends(get_settings)) -> dict[str, str]:
    import hashlib

    body = claude.load_command(name, settings)
    return {"name": name, "prompt": body, "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}
