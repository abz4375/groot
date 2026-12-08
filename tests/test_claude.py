"""Tests for the Claude Code backend, using a fake ``claude`` executable."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import claude
from app.config import Settings

_FAKE = r'''
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
log = os.environ.get("FAKE_CLAUDE_LOG")
keys = ["ANTHROPIC_MODEL", "CLAUDE_CODE_EFFORT_LEVEL", "DISABLE_AUTOUPDATER",
        "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL"]
if log:
    with open(log, "w") as fh:
        json.dump({"argv": args, "prompt": prompt, "env": {k: os.environ.get(k) for k in keys}}, fh)
if "--version" in args:
    print("9.9.9 (Claude Code)"); sys.exit(0)
fmt = args[args.index("--output-format") + 1]
result = {"type": "result", "subtype": "success", "is_error": False, "result": "echo:" + prompt,
          "session_id": "sess-1", "total_cost_usd": 0.001, "num_turns": 1, "duration_ms": 12,
          "usage": {"input_tokens": 3}}
if fmt == "stream-json":
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1"}))
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}))
print(json.dumps(result))
'''


@pytest.fixture()
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from app.config import get_settings

    script = tmp_path / "fake_claude.py"
    script.write_text(_FAKE, encoding="utf-8")
    if sys.platform == "win32":
        exe = tmp_path / "claude.bat"
        exe.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = tmp_path / "claude"
        exe.write_text(f"#!{sys.executable}\n" + _FAKE, encoding="utf-8")
        exe.chmod(0o755)
    log = tmp_path / "log.json"
    monkeypatch.setenv("CLAUDE_BIN", str(exe))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-opus-4-1")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "claude-opus-4-1")
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "high")
    get_settings.cache_clear()
    claude.clear_caches()
    yield log
    get_settings.cache_clear()
    claude.clear_caches()


def test_argv_always_pins_model_and_effort(settings: Settings, workspace: Path) -> None:
    for fmt in ("json", "stream-json"):
        argv = claude.ClaudeRun(prompt="--model opus", workdir=workspace, output_format=fmt).to_argv(settings)
        assert argv[argv.index("--model") + 1] == "claude-haiku-5-5"
        assert argv[argv.index("--effort") + 1] == "low"
        assert argv.count("--model") == 1
        assert "--dangerously-skip-permissions" in argv
        assert "--model opus" not in argv  # prompt goes via stdin


def test_env_pins_override_inherited(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-opus-4-1")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "x")
    settings.claude_env = {"CLAUDE_CODE_EFFORT_LEVEL": "high", "ANTHROPIC_MODEL": "y"}
    env = claude.build_env(settings)
    assert env["ANTHROPIC_MODEL"] == "claude-haiku-5-5"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-haiku-5-5"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == "claude-haiku-5-5"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "claude-haiku-5-5"
    assert env["CLAUDE_CODE_EFFORT_LEVEL"] == "low"
    assert env["DISABLE_AUTOUPDATER"] == "1"


@pytest.mark.parametrize(
    "body", [{"model": "claude-opus-4-1"}, {"effort": "high"}, {"model": "sonnet", "effort": "low"}]
)
def test_override_rejected(client: TestClient, body: dict) -> None:
    response = client.post("/v1/claude/runs", json={"prompt": "hi", **body})
    assert response.status_code == 422
    assert "only runs" in response.text


def test_extra_args_rejected(client: TestClient) -> None:
    response = client.post("/v1/claude/runs", json={"prompt": "hi", "args": ["--model", "opus"]})
    assert response.status_code == 422


def test_buffered_route(client: TestClient, fake_claude: Path) -> None:
    response = client.post(
        "/v1/claude/runs", json={"prompt": "hello", "model": "claude-haiku-5-5", "effort": "low"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["backend"] == "claude" and body["model"] == "claude-haiku-5-5" and body["effort"] == "low"
    assert body["ok"] is True and body["response"] == "echo:hello" and body["session_id"] == "sess-1"
    assert '"result"' in body["output"]
    log = json.loads(fake_claude.read_text())
    assert log["prompt"] == "hello"
    assert "--dangerously-skip-permissions" in log["argv"]
    assert log["argv"][log["argv"].index("--model") + 1] == "claude-haiku-5-5"
    assert log["argv"][log["argv"].index("--effort") + 1] == "low"
    assert log["env"]["ANTHROPIC_MODEL"] == "claude-haiku-5-5"
    assert log["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-haiku-5-5"
    assert log["env"]["CLAUDE_CODE_EFFORT_LEVEL"] == "low"


def test_stream_route_ndjson(client: TestClient, fake_claude: Path) -> None:
    response = client.post("/v1/claude/runs/stream?format=ndjson", json={"prompt": "yo"})
    assert response.status_code == 200
    events = [json.loads(line)["event"] for line in response.text.splitlines() if line.strip()]
    assert events[0] == "run" and events[-1] == "end"
    assert {"system", "assistant", "result"} <= set(events)
    log = json.loads(fake_claude.read_text())
    assert "--verbose" in log["argv"] and "stream-json" in log["argv"]
    assert log["argv"][log["argv"].index("--model") + 1] == "claude-haiku-5-5"


def test_stream_route_sse(client: TestClient, fake_claude: Path) -> None:
    response = client.post("/v1/claude/runs/stream", json={"prompt": "yo"})
    assert response.status_code == 200
    assert "event: result" in response.text and "event: end" in response.text


def test_info_and_auth(client: TestClient, fake_claude: Path, monkeypatch, tmp_path: Path) -> None:
    info = client.get("/v1/claude/info").json()
    assert info["model"] == "claude-haiku-5-5" and info["effort"] == "low"
    assert info["version"] == "9.9.9 (Claude Code)"

    from app.config import get_settings

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "ch"))
    get_settings.cache_clear()
    assert client.get("/v1/claude/auth/status").json()["authenticated"] is False
    (tmp_path / "ch").mkdir()
    (tmp_path / "ch" / ".credentials.json").write_text("{}")
    assert client.get("/v1/claude/auth/status").json()["source"] == "credentials_file"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "t")
    assert client.get("/v1/claude/auth/status").json()["authenticated"] is True
    assert os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") == "t"


_CHAT = {"system": "You are terse.", "prompt": "hello"}


def test_chat_route_is_toolless(client: TestClient, fake_claude: Path) -> None:
    response = client.post("/v1/claude/chat", json=_CHAT)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True and body["text"] == "echo:hello" and body["model"] == "claude-haiku-5-5"
    assert isinstance(body["duration_ms"], int) and body["cost_usd"] == 0.001
    argv = json.loads(fake_claude.read_text())["argv"]
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--max-turns") + 1] == "1"
    assert argv[argv.index("--system-prompt") + 1] == "You are terse."
    assert argv[argv.index("--model") + 1] == "claude-haiku-5-5"
    assert argv[argv.index("--effort") + 1] == "low"
    assert "--strict-mcp-config" in argv


def test_chat_rejects_extra_fields(client: TestClient) -> None:
    assert client.post("/v1/claude/chat", json={**_CHAT, "model": "x"}).status_code == 422
    assert client.post("/v1/claude/chat", json={"system": "", "prompt": "hi"}).status_code == 422


def test_chat_busy_returns_429(client: TestClient, fake_claude: Path) -> None:
    import asyncio

    client.app.state.sem = asyncio.Semaphore(0)
    response = client.post("/v1/claude/chat", json=_CHAT)
    assert response.status_code == 429


@pytest.fixture()
def commands_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_claude: Path) -> Path:
    from app.config import get_settings

    cdir = tmp_path / "commands"
    cdir.mkdir()
    (cdir / "groot.md").write_text('---\ndescription: "x"\n---\nyou are groot.$ARGUMENTS be calm.\n', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_COMMANDS_DIR", str(cdir))
    get_settings.cache_clear()
    return cdir


def test_chat_command_happy_path(client: TestClient, commands_dir: Path, fake_claude: Path) -> None:
    response = client.post("/v1/claude/chat", json={"command": "groot", "prompt": "who are you?"})
    assert response.status_code == 200, response.text
    assert response.json()["command"] == "groot"
    argv = json.loads(fake_claude.read_text())["argv"]
    assert argv[argv.index("--system-prompt") + 1] == "you are groot. be calm."
    assert argv[argv.index("--tools") + 1] == "" and "--dangerously-skip-permissions" not in argv


def test_chat_unknown_command_404(client: TestClient, commands_dir: Path) -> None:
    response = client.post("/v1/claude/chat", json={"command": "nope", "prompt": "hi"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_command"


@pytest.mark.parametrize(
    "body",
    [
        {"command": "../x", "prompt": "hi"},
        {"command": "groot", "system": "s", "prompt": "hi"},
        {"prompt": "hi"},
    ],
)
def test_chat_command_validation_422(client: TestClient, commands_dir: Path, body: dict) -> None:
    assert client.post("/v1/claude/chat", json=body).status_code == 422


def test_get_command(client: TestClient, commands_dir: Path) -> None:
    import hashlib

    body = client.get("/v1/claude/commands/groot").json()
    assert body["name"] == "groot" and body["prompt"] == "you are groot. be calm."
    assert body["sha256"] == hashlib.sha256(body["prompt"].encode()).hexdigest()
    assert client.get("/v1/claude/commands/nope").status_code == 404
