"""Tests for prize coupon web service: device cookies, blocking and one-time keys."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def test_prize_flow_sets_device_cookie_blocks_device_and_consumes_key_once(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from vortexcode.prizes import store
    from vortexcode.prizes.webapp import DEVICE_COOKIE, create_prizes_app

    demo_key = "oc_sk_demo_prize_key_1234567890"
    monkeypatch.setenv("VORTEX_PRIZE_DB", str(tmp_path / "prizes.sqlite3"))
    monkeypatch.setenv("VORTEX_PRIZE_KEY", demo_key)
    monkeypatch.setenv("VORTEX_PRIZE_TUNNEL_FILE", str(tmp_path / "tunnel.txt"))

    client = TestClient(create_prizes_app(), follow_redirects=False, base_url="https://testserver")
    coupon = client.get("/")
    assert coupon.status_code == 200
    assert "Страница выдачи купона" in coupon.text
    assert "no-store" in coupon.headers.get("cache-control", "")
    assert DEVICE_COOKIE in client.cookies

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

    digest = store.key_digest(demo_key)
    check = client.post("/api/prize/verify", json={"hash": digest})
    assert check.status_code == 200
    assert check.json() == {"issued": True, "activated": False}
    absent = client.post("/api/prize/verify", json={"hash": "0" * 64})
    assert absent.json()["issued"] is False

    first = client.post("/api/prize/activate", json={"hash": digest})
    assert first.status_code == 200
    assert first.json()["ok"] is True
    assert first.json()["already_used"] is False
    second = client.post("/api/prize/activate", json={"hash": digest})
    assert second.status_code == 200
    assert second.json()["ok"] is False
    assert second.json()["already_used"] is True
    check_after = client.post("/api/prize/verify", json={"hash": digest})
    assert check_after.json()["activated"] is True

    # Same device cookie is now blocked from receiving more coupons.
    blocked_page = client.get("/")
    assert blocked_page.status_code == 403
    assert "заблокировано" in blocked_page.text.lower() or "уже выдан" in blocked_page.text.lower()
    blocked_issue = client.get("/coupon/issue")
    assert blocked_issue.status_code == 403

    # Clearing cookies does not bypass the block for the same browser fingerprint.
    fresh_client = TestClient(create_prizes_app(), follow_redirects=False, base_url="https://testserver")
    fingerprint_blocked = fresh_client.get("/")
    assert fingerprint_blocked.status_code == 403

    other = client.get("/win?coupon=missing")
    assert other.status_code in (403, 410)
    assert client.get("/healthz").json() == {"ok": True, "service": "prizes"}


def test_different_device_cannot_use_coupon_bound_to_another_cookie(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from vortexcode.prizes.webapp import create_prizes_app

    monkeypatch.setenv("VORTEX_PRIZE_DB", str(tmp_path / "prizes.sqlite3"))
    monkeypatch.setenv("VORTEX_PRIZE_KEY", "oc_sk_demo_prize_key_1234567890")
    app = create_prizes_app()

    device_a = TestClient(app, follow_redirects=False, base_url="https://testserver")
    assert device_a.get("/").status_code == 200
    issued = device_a.get("/coupon/issue")
    assert issued.status_code == 303
    location = issued.headers["location"]

    device_b = TestClient(app, follow_redirects=False, base_url="https://testserver")
    other_headers = {"User-Agent": "OtherDevice/1.0", "Accept-Language": "en-US"}
    assert device_b.get("/", headers=other_headers).status_code == 200
    stolen = device_b.get(location, headers=other_headers)
    assert stolen.status_code == 410
    assert "другому устройству" in stolen.text.lower()

    # Coupon is still available for its real device.
    ok = device_a.get(location)
    assert ok.status_code == 200


def test_verify_and_consume_issued_key_use_remote_service(monkeypatch, tmp_path):
    from vortexcode.prizes import store

    monkeypatch.setenv("VORTEX_PRIZE_DB", str(tmp_path / "empty.sqlite3"))
    monkeypatch.setenv("VORTEX_PRIZE_URL", "https://example-tunnel.trycloudflare.com")
    key = "oc_sk_remote_key_123456"
    digest = store.key_digest(key)
    used = {"flag": False}
    calls: list[tuple[str, dict]] = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json))
        if url.endswith("/api/prize/verify"):
            return FakeResponse({"issued": json["hash"] == digest, "activated": used["flag"]})
        if url.endswith("/api/prize/activate"):
            if json["hash"] != digest:
                return FakeResponse({"ok": False, "issued": False, "already_used": False})
            if used["flag"]:
                return FakeResponse({"ok": False, "issued": True, "already_used": True})
            used["flag"] = True
            return FakeResponse({"ok": True, "issued": True, "already_used": False})
        return FakeResponse({})

    monkeypatch.setattr("requests.post", fake_post)
    ok = store.verify_issued_key(key)
    assert ok["issued"] is True and ok["activated"] is False and ok["source"] == "remote"
    bad = store.verify_issued_key("oc_sk_other_key_123456789")
    assert bad["issued"] is False and bad["reachable"] is True

    first = store.consume_issued_key(key)
    assert first["ok"] is True and first["already_used"] is False
    again = store.consume_issued_key(key)
    assert again["ok"] is False and again["already_used"] is True
    assert any(url.endswith("/api/prize/activate") for url, _ in calls)
