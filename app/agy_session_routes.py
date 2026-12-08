"""Per-visitor agy sessions (``/v1/agy/sessions``) and tool-restricted ``/v1/agy/chat``.

Server-to-server only (require_token). Codes, tokens and prompts are never logged.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Request, Response

from . import claude
from .agy_sessions import store
from .auth import require_token
from .claude_routes import acquire_fast
from .config import Settings, get_settings
from .models import AgyChatRequest, AgySessionComplete

router = APIRouter(prefix="/v1/agy", tags=["agy-sessions"], dependencies=[Depends(require_token)])


@router.post("/sessions")
async def create_session(settings: Settings = Depends(get_settings)) -> dict:
    return await store.create(settings)


@router.post("/sessions/{session_id}/complete")
async def complete_session(session_id: str, payload: AgySessionComplete) -> dict:
    return await store.complete(session_id, payload.code)


@router.get("/sessions/{session_id}")
async def session_status(session_id: str) -> dict:
    return store.status(session_id)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str) -> Response:
    await store.delete(session_id)
    return Response(status_code=204)


@router.post("/chat")
async def agy_chat(payload: AgyChatRequest, request: Request, settings: Settings = Depends(get_settings)) -> dict:
    session = store.require_authenticated(payload.session_id)
    persona = claude.load_command(payload.command, settings)
    sem = await acquire_fast(request, settings)
    started = time.monotonic()
    try:
        text, model = await store.chat(session, persona, payload.prompt)
    finally:
        sem.release()
    return {"ok": True, "text": text, "backend": "agy", "model": model, "command": payload.command,
            "duration_ms": int((time.monotonic() - started) * 1000)}
