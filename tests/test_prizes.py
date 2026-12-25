"""Tests for the two-page prize coupon web service and cross-host verification."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def test_prize_flow_issues_one_time_coupon_and_key(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from vortexcode.prizes import store
    from vortexcode.prizes.webapp import create_prizes_app

    demo_key = "oc_sk_demo_prize_key_1234567890"
    monkeypatch.setenv("VORTEX_PRIZE_DB", str(tmp_path / "prizes.sqlite3"))
    monkeypatch.setenv("VORTEX_PRIZE_KEY", demo_key)
    monkeypatch.setenv("VORTEX_PRIZE_TUNNEL_FILE", str(tmp_path / "tunnel.txt"))

    client = TestClient(create_prizes_app(), follow_redirects=False)
    coupon = client.get("/")
    assert coupon.status_code == 200
    assert "Страница выдачи купона" in coupon.text
    assert "no-store" in coupon.headers.get("cache-control", "")

    issued = client.get("/coupon/issue")
    assert issued.status_code == 303
    location = issued.headers["location"]
    assert location.startswith("/win?coupon=")

    win = client.get(location)
    assert win.status_code == 200
    low = win.text.lower()
    assert "выигрыш" in low
    assert "мой фирменный ключ" in low
    assert demo_key in win.text
    assert store.is_issued_key(demo_key)

    check = client.post("/api/prize/verify", json={"hash": store.key_digest(demo_key)})
    assert check.status_code == 200
    assert check.json()["issued"] is True
    absent = client.post("/api/prize/verify", json={"hash": "0" * 64})
    assert absent.json()["issued"] is False

    reuse = client.get(location)
    assert reuse.status_code == 410
    assert "уже использован" in reuse.text

    invalid = client.get("/win?coupon=missing")
    assert invalid.status_code == 410
    assert client.get("/healthz").json() == {"ok": True, "service": "prizes"}


def test_verify_issued_key_uses_remote_service(monkeypatch, tmp_path):
    from vortexcode.prizes import store

    monkeypatch.setenv("VORTEX_PRIZE_DB", str(tmp_path / "empty.sqlite3"))
    monkeypatch.setenv("VORTEX_PRIZE_URL", "https://example-tunnel.trycloudflare.com")
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"issued": calls[-1]["json"]["hash"] == store.key_digest("oc_sk_remote_key_123456")}

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setattr("requests.post", fake_post)
    ok = store.verify_issued_key("oc_sk_remote_key_123456")
    assert ok["issued"] is True and ok["source"] == "remote"
    assert calls[-1]["url"] == "https://example-tunnel.trycloudflare.com/api/prize/verify"
    bad = store.verify_issued_key("oc_sk_other_key_123456789")
    assert bad["issued"] is False and bad["reachable"] is True
