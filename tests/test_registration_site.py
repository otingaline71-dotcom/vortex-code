from __future__ import annotations

import sqlite3

import pytest

from registration_site.server import (
    RegistrationError,
    delete_registration,
    ensure_database,
    normalize_contact,
)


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
            "INSERT INTO registrations(platform, contact, created_at) VALUES (?, ?, ?)",
            ("telegram", "@test_user", "2026-12-22T00:00:00+00:00"),
        )
        connection.commit()
        record_id = connection.execute(
            "SELECT id FROM registrations"
        ).fetchone()[0]

    assert delete_registration(record_id, db_path) is True
    assert delete_registration(record_id, db_path) is False
