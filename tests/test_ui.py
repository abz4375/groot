"""Tests for the bundled dummy console UI."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_root_redirects_to_console(client: TestClient) -> None:
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/ui/"


def test_console_is_served_with_guide_button(client: TestClient) -> None:
    response = client.get("/ui/")

    assert response.status_code == 200
    assert "groot console" in response.text
    assert 'id="openGuide"' in response.text
    assert 'id="guideModal"' in response.text
    assert "/v1/runs/stream" in response.text
    assert 'id="terminal"' in response.text
    assert 'id="termHost"' in response.text


def test_console_vendor_assets_are_served(client: TestClient) -> None:
    for path in ("/ui/vendor/xterm.js", "/ui/vendor/xterm.css", "/ui/vendor/addon-fit.js"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.text
