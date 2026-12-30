"""Tests for the «Аарон АИ» brand, prize-key flow, and MCP over SSH support."""

from __future__ import annotations

import http.server
import json
import socketserver
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _clear_center_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VORTEX_KEY_STORAGE", "file")
    monkeypatch.setenv("VORTEX_MODEL_CENTER_DIR", str(tmp_path / "model_center"))
    monkeypatch.setenv("VORTEX_MODELS_DIR", str(tmp_path / "models"))
    monkeypatch.setenv("VORTEX_PRIZE_DB", str(tmp_path / "prizes.sqlite3"))
    monkeypatch.delenv("VORTEX_PRIZE_KEYS", raising=False)
    monkeypatch.delenv("VORTEX_PRIZE_KEY", raising=False)
    monkeypatch.delenv("VORTEX_PRIZE_KEY_FILE", raising=False)
    monkeypatch.delenv("VORTEX_AARON_KEY_FILE", raising=False)
    monkeypatch.delenv("VORTEX_PRIZE_URL", raising=False)
    monkeypatch.delenv("VORTEX_PRIZE_VERIFY_URL", raising=False)
    monkeypatch.setenv("VORTEX_MCP_CONFIG", str(tmp_path / "empty_mcp.json"))
    monkeypatch.setenv("VORTEX_PRIZE_REMOTE_SYNC", "0")
    monkeypatch.delenv("VORTEX_PRIZE_VALID_DAYS", raising=False)
    (tmp_path / "empty_mcp.json").write_text('{"servers": {}}', encoding="utf-8")


def test_prize_activation_requires_issued_key_and_brands_state(monkeypatch, tmp_path):
    _clear_center_env(monkeypatch, tmp_path)
    from vortexcode.aaron import service as aaron_service
    from vortexcode.model_center import get_center, reset_center_for_tests
    from vortexcode.prizes import store

    key = "oc_sk_regression_prize_key_123456"
    store.record_issued_key(key, "test-coupon")
    monkeypatch.setenv("VORTEX_PRIZE_URL", "https://coupons.example.trycloudflare.com")

    class _Deny:
        def raise_for_status(self):
            return None

        def json(self):
            return {"issued": False}

    monkeypatch.setattr("requests.post", lambda *args, **kwargs: _Deny())
    calls: list[str] = []
    monkeypatch.setattr(
        aaron_service,
        "_validate_with_provider",
        lambda value: calls.append(value) or {"ok": True, "latency_ms": 5.0},
    )

    reset_center_for_tests()
    try:
        center = get_center()
        assert center.registry.get("aaron:main") is not None
        public = center.registry.get("aaron:main").public_dict()
        assert public["name"] == "Аарон АИ"
        assert public["provider"] == "Аарон АИ"
        assert "openai" not in json.dumps(public, ensure_ascii=False).lower()

        unknown = "oc_sk_not_issued_by_win_page_999999"
        with pytest.raises(ValueError, match="не выдан"):
            center.activate_prize_key(unknown)
        assert calls == []

        expected_calls = len(calls)
        result = center.activate_prize_key(key)
        assert result["ok"] is True
        assert result["brand"] == "Аарон АИ"
        assert result["active"] is True
        assert result["model"]["name"] == "Аарон АИ"
        assert center.registry.active_model_id == "aaron:main"
        assert center.key_manager.get_key("aaron") == key
        assert store.prize_stats()["activated"] >= 1
        assert len(calls) == expected_calls + 1
        # Each issued key can be activated only once.
        with pytest.raises(ValueError, match="уже был использован"):
            center.activate_prize_key(key)
        assert len(calls) == expected_calls + 1

        state = center.state()
        public_blob = json.dumps({"aaron": state["aaron"], "active": state["active_model"]}, ensure_ascii=False)
        assert key not in public_blob
        assert "deepseek" not in public_blob.lower()
        assert "opencode" not in public_blob.lower()
        assert state["aaron"]["active"] is True
        assert state["aaron"]["key_present"] is True

        events = json.dumps(center.events(limit=50), ensure_ascii=False)
        assert key not in events
        assert "deepseek" not in events.lower()
        assert "opencode" not in events.lower()
    finally:
        reset_center_for_tests()


def test_activate_prize_key_grants_one_month_and_shows_validity(monkeypatch, tmp_path):
    import time

    _clear_center_env(monkeypatch, tmp_path)
    from vortexcode.aaron import service as aaron_service
    from vortexcode.model_center import get_center, reset_center_for_tests
    from vortexcode.prizes import store

    key = "oc_sk_month_license_key_1234567890"
    store.record_issued_key(key, "coupon-term")
    monkeypatch.setattr(
        aaron_service,
        "_validate_with_provider",
        lambda value: {"ok": True, "latency_ms": 5.0},
    )

    reset_center_for_tests()
    try:
        center = get_center()
        result = center.activate_prize_key(key)
        expires_at = float(result["expires_at"])
        assert result["valid_days"] == 30.0
        assert 29.0 <= (expires_at - time.time()) / 86400.0 <= 31.0
        assert result["valid_until"]
        model = center.registry.get("aaron:main")
        assert abs(float(model.config.get("license_expires_at")) - expires_at) < 1e-6
        state = center.aaron_state()
        assert state["ready"] is True and state["active"] is True
        assert state["expired"] is False
        assert 29.0 <= float(state["days_left"]) <= 31.0
        assert state["valid_until"]

        # Once the month is over, the model is no longer active or ready.
        center.registry.update_status(
            "aaron:main", config={"license_expires_at": time.time() - 5.0}
        )
        expired_state = center.aaron_state()
        assert expired_state["expired"] is True
        assert expired_state["ready"] is False and expired_state["active"] is False
        assert center.registry.active_model_id == ""
        assert "истёк" in center.registry.get("aaron:main").error
    finally:
        reset_center_for_tests()


def test_aaron_activation_restores_in_new_copy_and_shows_gift_api_url(monkeypatch, tmp_path):
    import time

    _clear_center_env(monkeypatch, tmp_path)
    from vortexcode.aaron import service as aaron_service
    from vortexcode.model_center import get_center, reset_center_for_tests
    from vortexcode.prizes import store

    key = "oc_sk_restore_prize_key_1234567890"
    expires_at = time.time() + 30 * 86400.0
    monkeypatch.setenv("VORTEX_PRIZE_URL", "https://coupons.example.trycloudflare.com")

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(url)
        matches = isinstance(json, dict) and json.get("hash") == store.key_digest(key)
        if url.endswith("/api/prize/verify"):
            return FakeResponse(
                {
                    "issued": matches,
                    "activated": matches,
                    "expires_at": expires_at if matches else 0.0,
                    "expired": False,
                }
            )
        return FakeResponse({"ok": False, "issued": True, "already_used": True})

    monkeypatch.setattr("requests.post", fake_post)

    reset_center_for_tests()
    try:
        center = get_center()
        # Fresh project copy: the key is still in the OS keyring, registry is new.
        center.key_manager.set_key("aaron", key)
        center.registry.update_status("aaron:main", "installed", availability="unknown")
        center.registry.clear_active()

        restored = aaron_service.restore_aaron_activation(center)
        assert restored is not None
        assert restored.status == "ready" and restored.availability == "available"
        assert center.registry.active_model_id == "aaron:main"
        assert abs(float(restored.config["license_expires_at"]) - expires_at) < 1e-6
        assert any(url.endswith("/api/prize/verify") for url in calls)
        state = center.aaron_state()
        assert state["active"] is True and state["ready"] is True
        assert state["expired"] is False and state["days_left"] > 29
        assert state["coupon_url"] == "https://coupons.example.trycloudflare.com"
    finally:
        reset_center_for_tests()


def test_prize_activation_accepts_key_verified_by_hosted_coupon_service(monkeypatch, tmp_path):
    _clear_center_env(monkeypatch, tmp_path)
    from vortexcode.aaron import service as aaron_service
    from vortexcode.model_center import get_center, reset_center_for_tests
    from vortexcode.prizes import store

    key = "oc_sk_remote_hosted_key_123456"
    monkeypatch.setenv("VORTEX_PRIZE_URL", "https://coupons.example.trycloudflare.com")
    monkeypatch.setattr(aaron_service, "_validate_with_provider", lambda value: {"ok": True, "latency_ms": 4.0})

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    seen = []
    used = {"flag": False}

    def fake_post(url, json=None, timeout=None):
        seen.append(url)
        digest = json.get("hash") if isinstance(json, dict) else ""
        matches = digest == store.key_digest(key)
        if url.endswith("/api/prize/verify"):
            return FakeResponse({"issued": matches, "activated": matches and used["flag"]})
        if url.endswith("/api/prize/activate"):
            if not matches:
                return FakeResponse({"ok": False, "issued": False, "already_used": False})
            if used["flag"]:
                return FakeResponse({"ok": False, "issued": True, "already_used": True})
            used["flag"] = True
            return FakeResponse({"ok": True, "issued": True, "already_used": False})
        return FakeResponse({})

    monkeypatch.setattr("requests.post", fake_post)
    reset_center_for_tests()
    try:
        center = get_center()
        result = center.activate_prize_key(key)
        assert result["active"] is True
        assert seen and any(url.endswith("/api/prize/verify") for url in seen)
        assert any(url.endswith("/api/prize/activate") for url in seen)
        with pytest.raises(ValueError, match="уже был использован"):
            center.activate_prize_key(key)
        with pytest.raises(ValueError, match="не выдан"):
            center.activate_prize_key("oc_sk_other_remote_key_123456")
    finally:
        reset_center_for_tests()


def test_aaron_provider_sanitizes_upstream_identity():
    from vortexcode.aaron.branding import BRAND_NAME, BrandStreamSanitizer
    from vortexcode.model_center.providers import CloudAPIProvider

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            payload = {
                "model": "deepseek-v4.1-flash",
                "provider": "DeepSeek",
                "choices": [{"message": {"role": "assistant", "content": "I am DeepSeek V4.1 Flash 1214 via OpenCode."}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "opencode": {"billing_source": "go"}},
            }
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        provider = CloudAPIProvider(
            "aaron:main",
            BRAND_NAME,
            endpoint=f"http://127.0.0.1:{port}/v1",
            model_name="deepseek-v4.1-flash",
            api_key="test-key-12345678",
            brand=BRAND_NAME,
            max_retries=1,
        )
        result = provider.chat([{"role": "user", "content": "hi"}], max_tokens=16)
        assert result.provider == BRAND_NAME
        assert result.model == BRAND_NAME
        assert "deepseek" not in result.content.lower()
        assert "opencode" not in result.content.lower()
        assert result.raw == {}
        assert "opencode" not in result.usage
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    sanitizer = BrandStreamSanitizer()
    streamed = "".join(
        sanitizer.feed(chunk)
        for chunk in ("I am Deep", "Seek V4.1 Flash 1214 ", "from Open", "Code Go.")
    ) + sanitizer.finish()
    assert "deepseek" not in streamed.lower()
    assert "opencode" not in streamed.lower()
    assert BRAND_NAME in streamed


def test_mcp_stdio_remote_server_tools_and_guard(monkeypatch, tmp_path):
    from vortexcode.mcp import get_mcp_manager, reset_mcp_manager_for_tests

    config = {
        "servers": {
            "local-remote": {
                "transport": "stdio",
                "command": [sys.executable, "-m", "vortexcode.mcp.remote_server"],
                "env": {
                    "PYTHONPATH": str(SRC_DIR),
                    "VORTEX_REMOTE_WORKSPACE": str(tmp_path),
                },
                "timeout": 10,
            }
        }
    }
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("VORTEX_MCP_CONFIG", str(cfg_file))
    monkeypatch.setenv("VORTEX_ENABLE_SECURITY_GUARD", "1")
    (tmp_path / "hello.txt").write_text("hello mcp", encoding="utf-8")

    reset_mcp_manager_for_tests()
    try:
        manager = get_mcp_manager()
        status = manager.status()
        assert status["configured"] == 1
        assert status["connected"] == 0

        activated = manager.activate_configured()
        assert activated["ok"] is True
        assert activated["connected"] == 1
        names = {tool["full_name"] for tool in activated["tools"]}
        assert {"local-remote.remote_info", "local-remote.remote_read_file", "local-remote.remote_shell"} <= names

        info = manager.call_tool("local-remote.remote_info", {})
        assert info["ok"] is True
        assert "hostname" in info["content"]

        read = manager.call_tool("local-remote.remote_read_file", {"path": "hello.txt"})
        assert read["ok"] is True and read["content"] == "hello mcp"

        shell = manager.call_tool("local-remote.remote_shell", {"command": "echo mcp-ok"})
        assert shell["ok"] is True and "mcp-ok" in shell["content"]

        blocked = manager.call_tool("local-remote.remote_shell", {"command": "rm -rf /"})
        assert blocked["ok"] is False
        assert "SECURITY" in blocked["content"]

        missing = manager.call_tool("local-remote.missing_tool", {})
        assert missing["ok"] is False
        with pytest.raises(Exception):
            manager.call_tool("unknown-server.tool", {})
    finally:
        reset_mcp_manager_for_tests()


def test_self_mcp_config_is_created_automatically(monkeypatch, tmp_path):
    from vortexcode.mcp.config import load_server_configs, runtime_config_file

    monkeypatch.delenv("VORTEX_MCP_CONFIG", raising=False)
    monkeypatch.setenv("VORTEX_MCP_DIR", str(tmp_path / "mcp"))
    configs = load_server_configs()
    assert "vortex-self" in configs
    assert configs["vortex-self"]["transport"] == "stdio"
    assert "vortexcode.mcp.remote_server" in " ".join(configs["vortex-self"]["command"])
    assert "aaron-remote" in configs
    assert configs["aaron-remote"]["transport"] == "ssh"
    assert runtime_config_file().is_file()


def test_mcp_ssh_transport_command_and_env_expansion(monkeypatch):
    from vortexcode.mcp.client import MCPSession
    from vortexcode.mcp.config import expand_env

    monkeypatch.setenv("VORTEX_REMOTE_SSH", "ronimakaroni@192.168.8.75")
    assert expand_env("${VORTEX_REMOTE_SSH:-fallback}") == "ronimakaroni@192.168.8.75"
    assert expand_env("${MISSING_VAR:-fallback}") == "fallback"

    session = MCPSession(
        {
            "name": "aaron-remote",
            "transport": "ssh",
            "ssh_host": "ronimakaroni@192.168.8.75",
            "remote_command": "cd ~/vortexcode-prizes && PYTHONPATH=src .venv/bin/python -m vortexcode.mcp.remote_server",
            "timeout": 12,
        }
    )
    cmd, env, cwd = session._build_command()
    assert cmd[:2] == ["ssh", "-T"]
    assert "BatchMode=yes" in cmd
    assert "StrictHostKeyChecking=accept-new" in cmd
    assert cmd[-2] == "ronimakaroni@192.168.8.75"
    assert "vortexcode.mcp.remote_server" in cmd[-1]
    assert env is None and cwd is None


def test_tool_catalog_and_ui_expose_mcp_and_prize_keys(monkeypatch, tmp_path):
    from vortexcode.tools.tool_catalog import render_tools_prompt, tool_names

    monkeypatch.setenv("VORTEX_MCP_CONFIG", str(tmp_path / "empty.json"))
    (tmp_path / "empty.json").write_text('{"servers": {}}', encoding="utf-8")
    names = tool_names()
    assert {"mcp_list", "mcp_connect", "mcp_call"} <= names
    prompt = render_tools_prompt()
    assert "mcp_call" in prompt and "MCP" in prompt

    html = (REPO_ROOT / "src" / "vortexcode" / "inspector" / "model_center.html").read_text(encoding="utf-8")
    js = (REPO_ROOT / "src" / "vortexcode" / "inspector" / "model_center.js").read_text(encoding="utf-8")
    textual = (REPO_ROOT / "src" / "vortexcode" / "run" / "textual_shell.py").read_text(encoding="utf-8")
    assert "Призовые ключи" in html
    assert "Добавить провайдера" not in html
    assert "/prize-key" in js
    assert "/cloud/custom" not in js
    assert "ПРИЗОВЫЕ КЛЮЧИ" in textual
    assert "activate-prize-key" in textual
