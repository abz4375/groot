"""Tests for the OAuth login URL routes."""

from __future__ import annotations

from types import SimpleNamespace

from app.login import _extract_login_url

_LOGIN_URL = "https://accounts.google.com/o/oauth2/auth?client_id=123&code_challenge=xyz&state=abc"


def test_extract_login_url_rejoins_wrapped_tui_lines() -> None:
    output = bytearray(
        b"Signing in...\n\n "
        + _LOGIN_URL.encode()
        + b"%2Fcallback\n 3A%2F%2Fdone&state=abc\n\n If you aren't redirected, paste the code below:\n"
    )

    assert _extract_login_url(output) == _LOGIN_URL + "%2Fcallback" + "3A%2F%2Fdone&state=abc"


def test_login_start_returns_url_and_session(client, monkeypatch) -> None:
    async def fake_start(settings, *, force=False):
        assert force is True
        return SimpleNamespace(
            id="login_abc123",
            login_url=_LOGIN_URL,
            expires_at=lambda: "2026-11-28T12:00:00+00:00",
        )

    monkeypatch.setattr("app.routes.login_manager.start", fake_start)

    response = client.post("/v1/auth/login?force=true")

    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == "login_abc123"
    assert body["login_url"] == _LOGIN_URL
    assert "complete" in body["instructions"]


def test_login_status_route(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.routes.login_manager.status",
        lambda session_id, settings: {
            "session_id": session_id,
            "state": "awaiting_code",
            "login_url": _LOGIN_URL,
            "authenticated": False,
            "expires_at": "2026-11-28T12:00:00+00:00",
            "error": None,
        },
    )

    response = client.get("/v1/auth/login/login_abc123")

    assert response.status_code == 200
    assert response.json()["state"] == "awaiting_code"


def test_login_complete_forwards_code(client, monkeypatch) -> None:
    async def fake_complete(session_id, code, settings):
        assert session_id == "login_abc123"
        assert code == "4/0abc"
        return {
            "session_id": session_id,
            "authenticated": True,
            "token_path": "/home/app/.gemini/antigravity-cli/antigravity-oauth-token",
            "message": "Logged in.",
        }

    monkeypatch.setattr("app.routes.login_manager.complete", fake_complete)

    response = client.post("/v1/auth/login/login_abc123/complete", json={"code": "4/0abc"})

    assert response.status_code == 200
    assert response.json()["authenticated"] is True


def test_login_complete_requires_code(client) -> None:
    response = client.post("/v1/auth/login/login_abc123/complete", json={"code": ""})

    assert response.status_code == 422


def test_login_complete_rejects_unknown_session(client) -> None:
    response = client.post("/v1/auth/login/does-not-exist/complete", json={"code": "4/0abc"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "login_session_not_found"
