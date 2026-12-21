#!/usr/bin/env python3
"""Small, self-hosted registration form; submissions stay in a private SQLite DB."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs


SITE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(
    os.environ.get(
        "VORTEX_REGISTRATION_DATA_DIR",
        Path.home() / ".local" / "share" / "vortex-registration",
    )
).expanduser()
DB_PATH = DATA_DIR / "registrations.sqlite3"
MAX_BODY_BYTES = 8_192
RATE_WINDOW_SECONDS = 60
RATE_LIMIT = 5
_requests_by_ip: dict[str, list[float]] = {}
_EMAIL_RE = re.compile(
    r"^[^@\s]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)


class RegistrationError(ValueError):
    pass


def normalize_email(raw: str) -> str:
    value = raw.strip().lower()
    if len(value) > 254 or not _EMAIL_RE.fullmatch(value):
        raise RegistrationError(
            "Укажи корректный адрес почты, например name@example.com."
        )
    return value


def normalize_contact(platform: str, contact: str) -> str:
    value = contact.strip()
    if platform == "telegram":
        username = value[1:] if value.startswith("@") else value
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            raise RegistrationError(
                "Укажи Telegram username: 5–32 символа, буквы, цифры или _."
            )
        return f"@{username}"
    if platform == "whatsapp":
        number = re.sub(r"[\s().-]", "", value)
        if number.startswith("00"):
            number = f"+{number[2:]}"
        elif not number.startswith("+"):
            number = f"+{number}"
        if not re.fullmatch(r"\+[1-9][0-9]{7,14}", number):
            raise RegistrationError(
                "Укажи номер WhatsApp в международном формате, например +14155552671."
            )
        return number
    raise RegistrationError("Выбери Telegram или WhatsApp.")


def ensure_database(db_path: Path = DB_PATH) -> None:
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        db_path.parent.chmod(0o700)
    except OSError:
        pass
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS registrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL CHECK(platform IN ('telegram', 'whatsapp')),
                contact TEXT NOT NULL,
                email TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(platform, contact)
            )
            """
        )
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(registrations)")
        }
        if "email" not in columns:
            connection.execute(
                "ALTER TABLE registrations ADD COLUMN email TEXT NOT NULL DEFAULT ''"
            )
    try:
        db_path.chmod(0o600)
    except OSError:
        pass


def _rate_limited(client_ip: str) -> bool:
    now = time.monotonic()
    recent = [
        stamp
        for stamp in _requests_by_ip.get(client_ip, [])
        if now - stamp < RATE_WINDOW_SECONDS
    ]
    if len(recent) >= RATE_LIMIT:
        _requests_by_ip[client_ip] = recent
        return True
    recent.append(now)
    _requests_by_ip[client_ip] = recent
    return False


def _json_bytes(payload: dict[str, str]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class RegistrationHandler(BaseHTTPRequestHandler):
    server_version = "RegistrationSite"
    sys_version = ""

    def log_message(self, _format: str, *_args: object) -> None:
        # Do not log IP addresses, contact values, or form bodies.
        return

    def _respond(
        self,
        status: int,
        body: bytes,
        content_type: str,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; "
            "frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            try:
                body = (SITE_DIR / "index.html").read_bytes()
            except OSError:
                self._respond(500, b"Site file unavailable.", "text/plain; charset=utf-8")
                return
            self._respond(200, body, "text/html; charset=utf-8")
        elif self.path == "/app.css":
            body = (SITE_DIR / "app.css").read_bytes()
            self._respond(200, body, "text/css; charset=utf-8")
        elif self.path == "/app.js":
            body = (SITE_DIR / "app.js").read_bytes()
            self._respond(200, body, "text/javascript; charset=utf-8")
        elif self.path == "/health":
            self._respond(200, b'{"ok":true}', "application/json; charset=utf-8")
        else:
            self._respond(404, b"Not found.", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        if self.path != "/register":
            self._respond(404, _json_bytes({"message": "Страница не найдена."}), "application/json; charset=utf-8")
            return
        if _rate_limited(self.client_address[0]):
            self._respond(429, _json_bytes({"message": "Слишком много попыток. Попробуй позже."}), "application/json; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 1 or length > MAX_BODY_BYTES:
            self._respond(413, _json_bytes({"message": "Некорректный размер формы."}), "application/json; charset=utf-8")
            return
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            self._respond(415, _json_bytes({"message": "Форма отправлена в неподдерживаемом формате."}), "application/json; charset=utf-8")
            return
        try:
            encoded = self.rfile.read(length).decode("utf-8")
            fields = parse_qs(encoded, keep_blank_values=True, max_num_fields=8)
        except (UnicodeDecodeError, ValueError):
            self._respond(400, _json_bytes({"message": "Не удалось прочитать форму."}), "application/json; charset=utf-8")
            return
        if fields.get("website", [""])[0].strip():
            self._respond(400, _json_bytes({"message": "Не удалось проверить отправку."}), "application/json; charset=utf-8")
            return
        if fields.get("consent", [""])[0] != "yes":
            self._respond(400, _json_bytes({"message": "Нужно согласиться на хранение контактных данных."}), "application/json; charset=utf-8")
            return
        try:
            platform = fields.get("platform", [""])[0]
            contact = normalize_contact(platform, fields.get("contact", [""])[0])
            email = normalize_email(fields.get("email", [""])[0])
        except RegistrationError as exc:
            self._respond(400, _json_bytes({"message": str(exc)}), "application/json; charset=utf-8")
            return

        ensure_database(DB_PATH)
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            with sqlite3.connect(DB_PATH, timeout=5) as connection:
                duplicate = connection.execute(
                    "SELECT 1 FROM registrations WHERE (platform = ? AND contact = ?) OR email = ? LIMIT 1",
                    (platform, contact, email),
                ).fetchone()
                if duplicate:
                    self._respond(
                        200,
                        _json_bytes(
                            {"message": "Этот контакт или почта уже зарегистрированы."}
                        ),
                        "application/json; charset=utf-8",
                    )
                    return
                connection.execute(
                    "INSERT INTO registrations(platform, contact, email, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (platform, contact, email, created_at),
                )
        except sqlite3.IntegrityError:
            self._respond(
                200,
                _json_bytes({"message": "Этот контакт уже зарегистрирован."}),
                "application/json; charset=utf-8",
            )
            return
        except sqlite3.Error:
            self._respond(
                500,
                _json_bytes({"message": "Не удалось сохранить заявку. Попробуй позже."}),
                "application/json; charset=utf-8",
            )
            return
        self._respond(
            201,
            _json_bytes({"message": "Готово! Контакт сохранён на сервере."}),
            "application/json; charset=utf-8",
        )


def export_csv(destination: Path | None = None) -> Path:
    ensure_database()
    output = destination or (DATA_DIR / "registrations.csv")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as connection, output.open(
        "w", encoding="utf-8", newline=""
    ) as stream:
        writer = csv.writer(stream)
        writer.writerow(("id", "platform", "contact", "email", "created_at"))
        writer.writerows(
            connection.execute(
                "SELECT id, platform, contact, email, created_at"
                " FROM registrations ORDER BY id"
            )
        )
    try:
        output.chmod(0o600)
    except OSError:
        pass
    return output


def delete_registration(record_id: int, db_path: Path = DB_PATH) -> bool:
    ensure_database(db_path)
    with sqlite3.connect(db_path) as connection:
        cursor = connection.execute(
            "DELETE FROM registrations WHERE id = ?", (record_id,)
        )
        return cursor.rowcount > 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--export", action="store_true", help="Export contacts to a private CSV file.")
    parser.add_argument("--delete", type=int, metavar="ID", help="Delete one registration by ID.")
    args = parser.parse_args()

    os.umask(0o077)
    if args.export:
        print(f"Экспорт сохранён в закрытый файл: {export_csv()}")
        return
    if args.delete is not None:
        print("Запись удалена." if delete_registration(args.delete) else "Запись не найдена.")
        return

    ensure_database()
    server = ThreadingHTTPServer((args.host, args.port), RegistrationHandler)
    try:
        print(f"Сайт регистрации доступен по адресу http://{args.host}:{args.port}/")
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
