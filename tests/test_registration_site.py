from __future__ import annotations

import sqlite3
import threading
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

import registration_site.server as registration_server
from registration_site.server import (
    RegistrationError,
    delete_registration,
    ensure_database,
    normalize_contact,
    normalize_email,
)


def test_normalize_email() -> None:
    assert normalize_email("  User@Example.COM ") == "user@example.com"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "plain",
        "a@b",
        "@example.com",
        "user@exam_ple.com",
        "user@" + "x" * 250 + ".com",
    ],
)
def test_reject_invalid_email(raw: str) -> None:
    with pytest.raises(RegistrationError):
        normalize_email(raw)


def test_normalize_telegram_username() -> None:
    assert normalize_contact("telegram", " @Vortex_user ") == "@Vortex_user"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+1 (415) 555-2671", "+14155552671"),
        ("00442079460000", "+442079460000"),
    ],
)
def test_normalize_whatsapp_phone(raw: str, expected: str) -> None:
    assert normalize_contact("whatsapp", raw) == expected


@pytest.mark.parametrize(
    ("platform", "contact"),
    [
        ("telegram", "abc"),
        ("telegram", "@user@name"),
        ("whatsapp", "1234"),
        ("sms", "contact"),
    ],
)
def test_reject_invalid_contact(platform: str, contact: str) -> None:
    with pytest.raises(RegistrationError):
        normalize_contact(platform, contact)


def test_database_schema_and_single_record_deletion(tmp_path) -> None:
    db_path = tmp_path / "private" / "registrations.sqlite3"
    ensure_database(db_path)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO registrations(platform, contact, email, created_at)"
            " VALUES (?, ?, ?, ?)",
            ("telegram", "@test_user", "user@example.com", "2026-12-22T00:00:00+00:00"),
        )
        connection.commit()
        record_id = connection.execute(
            "SELECT id FROM registrations"
        ).fetchone()[0]

    assert delete_registration(record_id, db_path) is True
    assert delete_registration(record_id, db_path) is False


def test_http_form_stores_only_consented_contact(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "private" / "registrations.sqlite3"
    monkeypatch.setattr(registration_server, "DB_PATH", db_path)
    registration_server._requests_by_ip.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), registration_server.RegistrationHandler)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    base_url = f"http://127.0.0.1:{httpd.server_port}"
    try:
        body = urlencode(
            {
                "platform": "telegram",
                "contact": "@vortex_test",
                "email": "user@example.com",
                "consent": "yes",
                "website": "",
            }
        ).encode()
        request = Request(
            f"{base_url}/register",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urlopen(request, timeout=3) as response:
            assert response.status == 201
        with sqlite3.connect(db_path) as connection:
            rows = connection.execute(
                "SELECT platform, contact, email FROM registrations"
            ).fetchall()
        assert rows == [("telegram", "@vortex_test", "user@example.com")]
    finally:
        httpd.shutdown()
        httpd.server_close()
        worker.join(timeout=3)


def test_http_form_rejects_duplicate_email(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "private" / "registrations.sqlite3"
    monkeypatch.setattr(registration_server, "DB_PATH", db_path)
    registration_server._requests_by_ip.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), registration_server.RegistrationHandler)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    base_url = f"http://127.0.0.1:{httpd.server_port}"
    try:
        body = urlencode(
            {
                "platform": "telegram",
                "contact": "@vortex_test",
                "email": "user@example.com",
                "consent": "yes",
                "website": "",
            }
        ).encode()
        request = Request(
            f"{base_url}/register",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urlopen(request, timeout=3) as response:
            assert response.status == 201
        with urlopen(request, timeout=3) as response:
            assert response.status == 200
        with sqlite3.connect(db_path) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM registrations"
            ).fetchone()[0]
        assert count == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        worker.join(timeout=3)
