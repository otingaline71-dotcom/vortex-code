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
    payload = check.json()
    assert payload["issued"] is True and payload["activated"] is False
    assert payload["expires_at"] == 0.0 and payload["expired"] is False
    absent = client.post("/api/prize/verify", json={"hash": "0" * 64})
    assert absent.json()["issued"] is False

    first = client.post("/api/prize/activate", json={"hash": digest})
    assert first.status_code == 200
    assert first.json()["ok"] is True
    assert first.json()["already_used"] is False
    expires_at = float(first.json()["expires_at"])
    assert expires_at > 0
    assert 29.0 <= (expires_at - store.time.time()) / 86400.0 <= 31.0
    second = client.post("/api/prize/activate", json={"hash": digest})
    assert second.status_code == 200
    assert second.json()["ok"] is False
    assert second.json()["already_used"] is True
    check_after = client.post("/api/prize/verify", json={"hash": digest})
    assert check_after.json()["activated"] is True
    assert float(check_after.json()["expires_at"]) == expires_at
    assert check_after.json()["expired"] is False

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


def test_prize_key_is_valid_for_one_month_and_then_expires(monkeypatch, tmp_path):
    import time

    from vortexcode.prizes import store

    monkeypatch.setenv("VORTEX_PRIZE_DB", str(tmp_path / "prizes.sqlite3"))
    monkeypatch.setenv("VORTEX_PRIZE_TUNNEL_FILE", str(tmp_path / "tunnel.txt"))
    monkeypatch.setenv("VORTEX_PRIZE_REMOTE_SYNC", "0")
    monkeypatch.delenv("VORTEX_PRIZE_VALID_DAYS", raising=False)
    monkeypatch.delenv("VORTEX_PRIZE_URL", raising=False)
    monkeypatch.delenv("VORTEX_PRIZE_VERIFY_URL", raising=False)
    assert store.prize_valid_days() == 30.0

    key = "oc_sk_one_month_key_1234567890"
    store.record_issued_key(key, "coupon-1")
    before = time.time()
    consumed = store.consume_issued_key(key)
    assert consumed["ok"] is True and consumed["already_used"] is False
    expires_at = float(consumed["expires_at"])
    assert 30 * 86400 - 5 <= expires_at - before <= 30 * 86400 + 5

    valid = store.verify_issued_key(key)
    assert valid["issued"] is True and valid["activated"] is True
    assert valid["expired"] is False
    assert abs(float(valid["expires_at"]) - expires_at) < 1e-6

    # Move the stored expiry into the past: verification now reports an expired key.
    con = store._connect(create=False)
    con.execute(
        "UPDATE issued_keys SET expires_at = ? WHERE key_hash = ?",
        (time.time() - 10.0, store.key_digest(key)),
    )
    con.close()
    expired = store.verify_issued_key(key)
    assert expired["expired"] is True


def test_legacy_issued_keys_table_is_migrated_for_verify(monkeypatch, tmp_path):
    import sqlite3
    import time

    from fastapi.testclient import TestClient

    from vortexcode.prizes import store
    from vortexcode.prizes.webapp import create_prizes_app

    db = tmp_path / "prizes.sqlite3"
    key = "oc_sk_legacy_key_1234567890"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE issued_keys ("
        "key_hash TEXT PRIMARY KEY, coupon_id TEXT NOT NULL, "
        "issued_at REAL NOT NULL, activated_at REAL)"
    )
    con.execute("INSERT INTO issued_keys VALUES (?, ?, ?, ?)", (store.key_digest(key), "c", time.time(), None))
    con.commit()
    con.close()
    monkeypatch.setenv("VORTEX_PRIZE_DB", str(db))
    monkeypatch.setenv("VORTEX_PRIZE_KEY", key)
    monkeypatch.setenv("VORTEX_PRIZE_TUNNEL_FILE", str(tmp_path / "tunnel.txt"))

    client = TestClient(create_prizes_app(), follow_redirects=False, base_url="https://testserver")
    payload = client.post("/api/prize/verify", json={"hash": store.key_digest(key)}).json()
    assert payload["issued"] is True and payload["activated"] is False
    activated = client.post("/api/prize/activate", json={"hash": store.key_digest(key)}).json()
    assert activated["ok"] is True
    assert float(activated["expires_at"]) > time.time() + 29 * 86400


def test_sync_coupon_url_finds_live_gift_api_and_caches_it(monkeypatch, tmp_path):
    from vortexcode.prizes import store

    monkeypatch.delenv("VORTEX_PRIZE_URL", raising=False)
    monkeypatch.delenv("VORTEX_PRIZE_VERIFY_URL", raising=False)
    monkeypatch.setenv("VORTEX_PRIZE_DB", str(tmp_path / "prizes.sqlite3"))
    monkeypatch.setenv("VORTEX_PRIZE_TUNNEL_FILE", str(tmp_path / "prize_tunnel_url.txt"))
    monkeypatch.setenv("VORTEX_PRIZE_REMOTE_SYNC", "1")
    live = "https://gift-api.example.test"
    monkeypatch.setattr(store, "remote_tunnel_url", lambda timeout=5.0: live)
    monkeypatch.setattr(store, "probe_coupon_url", lambda url, timeout=4.0: url == live)

    assert store.coupon_url() == ""
    assert store.sync_coupon_url(force=True) == live
    assert store.coupon_url() == live
    assert (tmp_path / "prize_tunnel_url.txt").read_text(encoding="utf-8").strip() == live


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
