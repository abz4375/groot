"""Tests for the persistent PTY terminal routes (no real PTY needed)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

_STATUS = {
    "session_id": "term_abc123",
    "state": "running",
    "pid": 4242,
    "exit_code": None,
    "cols": 120,
    "rows": 36,
    "bytes_in": 3,
    "bytes_out": 12,
    "subscribers": 0,
    "dropped_chunks": 0,
    "created_at": "2026-11-29T06:00:00+00:00",
    "command": ["agy", "--dangerously-skip-permissions"],
    "workdir": "/workspace",
}


def _fake_session():
    return SimpleNamespace(
        id="term_abc123",
        proc=SimpleNamespace(pid=4242, returncode=None),
        status=lambda: dict(_STATUS),
    )


def test_create_terminal_returns_ws_path(client: TestClient, monkeypatch) -> None:
    captured = {}

    async def fake_create(settings, **kwargs):
        captured.update(kwargs)
        return _fake_session()

    monkeypatch.setattr("app.routes.terminal_manager.create", fake_create)

    response = client.post(
        "/v1/terminal/sessions",
        json={"workdir": ".", "cols": 100, "rows": 30, "mode": "auto"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == "term_abc123"
    assert body["websocket_path"] == "/v1/terminal/term_abc123/ws"
    assert body["input_path"] == "/v1/terminal/term_abc123/input"
    assert captured["cols"] == 100
    assert captured["mode"] == "auto"


def test_create_terminal_rejects_unknown_field(client: TestClient) -> None:
    response = client.post("/v1/terminal/sessions", json={"nope": 1})
    assert response.status_code == 422


def test_list_and_status_terminals(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr("app.routes.terminal_manager.list", lambda: [dict(_STATUS)])
    monkeypatch.setattr("app.routes.terminal_manager.status", lambda sid: dict(_STATUS))

    listed = client.get("/v1/terminal/sessions")
    assert listed.status_code == 200
    assert listed.json()["sessions"][0]["session_id"] == "term_abc123"

    one = client.get("/v1/terminal/sessions/term_abc123")
    assert one.status_code == 200
    assert one.json()["pid"] == 4242


def test_terminal_input_and_resize(client: TestClient, monkeypatch) -> None:
    writes = []
    resized = []

    monkeypatch.setattr(
        "app.routes.terminal_manager.write", lambda sid, data: writes.append((sid, data)) or len(data)
    )
    monkeypatch.setattr(
        "app.routes.terminal_manager.resize", lambda sid, cols, rows: resized.append((sid, cols, rows))
    )

    sent = client.post("/v1/terminal/term_abc123/input", json={"data": "hi\r"})
    assert sent.status_code == 200
    assert sent.json()["bytes_written"] == 3
    assert writes == [("term_abc123", b"hi\r")]

    resized_response = client.post(
        "/v1/terminal/term_abc123/resize", json={"cols": 90, "rows": 24}
    )
    assert resized_response.status_code == 200
    assert resized == [("term_abc123", 90, 24)]


def test_terminal_input_requires_data(client: TestClient) -> None:
    assert client.post("/v1/terminal/term_abc123/input", json={"data": ""}).status_code == 422


def test_delete_terminal(client: TestClient, monkeypatch) -> None:
    deleted = []

    async def fake_delete(sid):
        deleted.append(sid)

    monkeypatch.setattr("app.routes.terminal_manager.delete", fake_delete)

    response = client.delete("/v1/terminal/term_abc123")
    assert response.status_code == 200
    assert response.json()["state"] == "deleted"
    assert deleted == ["term_abc123"]


def test_terminal_websocket_streams_replay_and_input(client: TestClient, monkeypatch) -> None:
    writes = []
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    queue.put_nowait(b"!")

    monkeypatch.setattr("app.routes.terminal_manager.get", lambda sid: object())
    monkeypatch.setattr("app.routes.terminal_manager.replay_bytes", lambda sid: b"hello")
    monkeypatch.setattr("app.routes.terminal_manager.subscribe", lambda sid: queue)
    monkeypatch.setattr("app.routes.terminal_manager.unsubscribe", lambda sid, q: None)
    def fake_write(sid, data):
        writes.append((sid, data))
        queue.put_nowait(None)  # let the server close once the input is handled
        return len(data)

    monkeypatch.setattr("app.routes.terminal_manager.write", fake_write)

    with client.websocket_connect("/v1/terminal/term_abc123/ws") as ws:
        assert ws.receive_text() == "hello"
        assert ws.receive_text() == "!"
        ws.send_text("x")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()

    assert writes == [("term_abc123", b"x")]


def test_terminal_websocket_unknown_session_is_closed(client: TestClient, monkeypatch) -> None:
    def missing(sid):
        from app.errors import ApiError

        raise ApiError(404, "terminal_session_not_found", "Unknown terminal session.")

    monkeypatch.setattr("app.routes.terminal_manager.get", missing)

    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/v1/terminal/nope/ws") as ws:
        ws.receive_text()
