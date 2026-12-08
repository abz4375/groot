"""Per-visitor agy sessions, with the PTY login and agy run faked."""

from __future__ import annotations

import asyncio
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import agy, agy_sessions
from app.login import LoginManager


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: TestClient):
    from app.config import get_settings

    cdir = tmp_path / "commands"
    cdir.mkdir()
    (cdir / "groot.md").write_text("---\nd: x\n---\nyou are groot.", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_COMMANDS_DIR", str(cdir))
    monkeypatch.setenv("AGY_SESSIONS_ROOT", str(tmp_path / "sessions"))
    get_settings.cache_clear()

    clock = {"t": 1000.0}
    monkeypatch.setattr(agy_sessions, "_now", lambda: clock["t"])

    async def fake_start(self, settings, *, force=False):
        return types.SimpleNamespace(id="login_x", login_url="https://accounts.google.com/o/oauth2/auth?x=1")

    async def fake_complete(self, login_id, code, settings):
        if code != "good":
            raise agy_sessions.ApiError(401, "login_failed", "bad")
        settings.token_path.parent.mkdir(parents=True, exist_ok=True)
        settings.token_path.write_text("secret")
        return {}

    monkeypatch.setattr(LoginManager, "start", fake_start)
    monkeypatch.setattr(LoginManager, "complete", fake_complete)

    calls: list[dict] = []

    async def fake_run(run, settings, metadata=None):
        calls.append({"argv": run.to_argv(settings), "home": settings.agy_env["HOME"], "cwd": run.workdir})
        return {"ok": True, "response": "hi from agy", "exit_code": 0}

    monkeypatch.setattr(agy, "run_buffered", fake_run)
    agy_sessions.store._sessions.clear()
    yield types.SimpleNamespace(clock=clock, calls=calls, client=client)
    agy_sessions.store._sessions.clear()
    get_settings.cache_clear()


def _login(c: TestClient) -> str:
    sid = c.post("/v1/agy/sessions").json()["session_id"]
    r = c.post(f"/v1/agy/sessions/{sid}/complete", json={"code": "good"})
    assert r.status_code == 200 and r.json()["authenticated"] is True
    return sid


def test_lifecycle(env) -> None:
    c = env.client
    created = c.post("/v1/agy/sessions").json()
    assert created["login_url"].startswith("https://accounts.google.com/") and created["expires_at"]
    sid = created["session_id"]
    chat = {"session_id": sid, "command": "groot", "prompt": "who?"}
    assert c.post("/v1/agy/chat", json=chat).json()["error"]["code"] == "login_required"
    assert c.post(f"/v1/agy/sessions/{sid}/complete", json={"code": "bad"}).status_code == 400
    assert c.post(f"/v1/agy/sessions/{sid}/complete", json={"code": "good"}).status_code == 200
    assert c.get(f"/v1/agy/sessions/{sid}").json()["authenticated"] is True
    r = c.post("/v1/agy/chat", json=chat)
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "hi from agy" and r.json()["backend"] == "agy" and r.json()["command"] == "groot"
    argv = env.calls[0]["argv"]
    assert "--dangerously-skip-permissions" not in argv
    assert {"--sandbox", "--disable-slash-commands"} <= set(argv) and argv[argv.index("--mode") + 1] == "plan"
    assert argv[argv.index("-p") + 1].startswith("you are groot.")
    home = Path(env.calls[0]["home"])
    assert home.is_dir()
    assert c.delete(f"/v1/agy/sessions/{sid}").status_code == 204
    assert not home.exists()
    assert c.delete(f"/v1/agy/sessions/{sid}").status_code == 204
    assert c.get(f"/v1/agy/sessions/{sid}").status_code == 404
    assert c.post("/v1/agy/chat", json={**chat, "command": "nope"}).status_code == 401


def test_homes_isolated(env) -> None:
    c = env.client
    for sid in (_login(c), _login(c)):
        c.post("/v1/agy/chat", json={"session_id": sid, "command": "groot", "prompt": "x"})
    assert env.calls[0]["home"] != env.calls[1]["home"]


def test_expiry_and_reaper(env) -> None:
    c = env.client
    sid = _login(c)
    pending = c.post("/v1/agy/sessions").json()["session_id"]
    env.clock["t"] += 901
    chat = {"session_id": sid, "command": "groot", "prompt": "x"}
    assert c.post("/v1/agy/chat", json=chat).status_code == 401
    assert c.post(f"/v1/agy/sessions/{pending}/complete", json={"code": "good"}).status_code == 410
    assert asyncio.run(agy_sessions.store.reap()) == 1  # the authenticated one; pending was deleted on 410
    assert c.get(f"/v1/agy/sessions/{sid}").status_code == 404


def test_unknown_paths(env) -> None:
    c = env.client
    assert c.post("/v1/agy/sessions/nope/complete", json={"code": "x"}).status_code == 404
    sid = _login(c)
    r = c.post("/v1/agy/chat", json={"session_id": sid, "command": "nope", "prompt": "x"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "unknown_command"
    assert c.post("/v1/agy/chat", json={"session_id": sid, "command": "groot", "prompt": "x", "x": 1}).status_code == 422
