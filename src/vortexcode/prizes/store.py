"""Persistent store for prize coupons and issued key digests (shared by web and app)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from vortexcode import REPO_ROOT

_LOCK = threading.RLock()
DEFAULT_COUPON_TTL = 600.0


def prize_db_path() -> Path:
    override = (os.environ.get("VORTEX_PRIZE_DB") or "").strip()
    if override:
        return Path(override).expanduser()
    return REPO_ROOT / ".vortex_memory" / "prizes.sqlite3"


def tunnel_url_file() -> Path:
    override = (os.environ.get("VORTEX_PRIZE_TUNNEL_FILE") or "").strip()
    if override:
        return Path(override).expanduser()
    return prize_db_path().parent / "prize_tunnel_url.txt"


def coupon_url() -> str:
    override = (os.environ.get("VORTEX_PRIZE_URL") or os.environ.get("VORTEX_PRIZE_VERIFY_URL") or "").strip()
    if override.startswith(("http://", "https://")):
        return override.rstrip("/")
    for path in (tunnel_url_file(), prize_db_path().parent / "prize_tunnel_url.txt"):
        try:
            value = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        except (OSError, IndexError):
            continue
        if value.startswith(("http://", "https://")):
            return value.rstrip("/")
    return ""


def key_digest(key: str) -> str:
    return hashlib.sha256((key or "").strip().encode("utf-8")).hexdigest()


def _read_key_file(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    keys: list[str] = []
    for line in lines:
        clean = line.strip()
        if not clean or clean.startswith("#"):
            continue
        keys.append(clean)
    return keys


def _read_local_credential() -> list[str]:
    candidates: list[Path] = []
    override = (os.environ.get("VORTEX_AARON_CREDENTIAL_DB") or "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(Path.home() / ".local" / "share" / "opencode" / "opencode.db")
    for db_path in candidates:
        if not db_path.is_file():
            continue
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            row = con.execute(
                "SELECT value FROM credential WHERE integration_id = 'opencode' LIMIT 1"
            ).fetchone()
            con.close()
        except sqlite3.Error:
            continue
        if not row or not row[0]:
            continue
        try:
            payload = json.loads(str(row[0]))
        except ValueError:
            continue
        key = str(payload.get("key") or "").strip() if isinstance(payload, dict) else ""
        if key:
            return [key]
    return []


def read_prize_keys() -> list[str]:
    """Read prize key source without printing or logging raw values."""

    inline = (os.environ.get("VORTEX_PRIZE_KEYS") or os.environ.get("VORTEX_PRIZE_KEY") or "").strip()
    if inline:
        return [part.strip() for part in inline.replace(",", "\n").splitlines() if part.strip()]
    for env_name in ("VORTEX_PRIZE_KEY_FILE", "VORTEX_AARON_KEY_FILE"):
        path_raw = (os.environ.get(env_name) or "").strip()
        if path_raw:
            keys = _read_key_file(Path(path_raw).expanduser())
            if keys:
                return keys
    return _read_local_credential()


def _connect(create: bool = True) -> sqlite3.Connection | None:
    path = prize_db_path()
    if not create and not path.is_file():
        return None
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    if create:
        con.execute("PRAGMA journal_mode=WAL")
    return con


def ensure_schema() -> None:
    with _LOCK:
        con = _connect(create=True)
        assert con is not None
        try:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS coupons (
                    id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    claimed_at REAL,
                    issued_key_hash TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS issued_keys (
                    key_hash TEXT PRIMARY KEY,
                    coupon_id TEXT NOT NULL,
                    issued_at REAL NOT NULL,
                    activated_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_issued_coupon ON issued_keys(coupon_id);
                """
            )
            columns = {row[1] for row in con.execute("PRAGMA table_info(coupons)")}
            if "issued_key_hash" not in columns:
                con.execute(
                    "ALTER TABLE coupons ADD COLUMN issued_key_hash TEXT NOT NULL DEFAULT ''"
                )
        finally:
            con.close()


def create_coupon(ttl_seconds: float = DEFAULT_COUPON_TTL) -> str:
    ensure_schema()
    now = time.time()
    ttl = max(30.0, min(float(ttl_seconds or DEFAULT_COUPON_TTL), 3600.0))
    coupon_id = secrets.token_urlsafe(18)
    with _LOCK:
        con = _connect(create=True)
        assert con is not None
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "DELETE FROM coupons WHERE expires_at < ? AND claimed_at IS NULL",
                (now - 3600.0,),
            )
            con.execute(
                "INSERT INTO coupons(id, created_at, expires_at) VALUES (?, ?, ?)",
                (coupon_id, now, now + ttl),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
    return coupon_id


def claim_coupon(coupon_id: str) -> dict[str, Any]:
    """Consume a one-time coupon. Returns ``{ok, error}``."""

    clean_id = (coupon_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "Купон не указан."}
    ensure_schema()
    now = time.time()
    with _LOCK:
        con = _connect(create=True)
        assert con is not None
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT created_at, expires_at, claimed_at FROM coupons WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if row is None:
                con.execute("ROLLBACK")
                return {"ok": False, "error": "Купон не найден. Получите новый купон на странице выдачи."}
            if row["claimed_at"] is not None:
                con.execute("ROLLBACK")
                return {"ok": False, "error": "Этот купон уже использован. Получите новый купон."}
            if float(row["expires_at"]) < now:
                con.execute("ROLLBACK")
                return {"ok": False, "error": "Срок действия купона истёк. Получите новый купон."}
            con.execute("UPDATE coupons SET claimed_at = ? WHERE id = ?", (now, clean_id))
            con.execute("COMMIT")
            return {"ok": True}
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()


def record_issued_key(key: str, coupon_id: str = "setup") -> str:
    """Register a key digest as issued by the win page; returns the digest."""

    clean = (key or "").strip()
    if not clean:
        raise ValueError("Пустой призовой ключ.")
    digest = key_digest(clean)
    ensure_schema()
    now = time.time()
    with _LOCK:
        con = _connect(create=True)
        assert con is not None
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT OR IGNORE INTO issued_keys(key_hash, coupon_id, issued_at) VALUES (?, ?, ?)",
                (digest, str(coupon_id or "setup")[:120], now),
            )
            con.execute(
                "UPDATE coupons SET issued_key_hash = ? WHERE id = ?",
                (digest, str(coupon_id or "setup")),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
    return digest


def is_issued_key(key: str) -> bool:
    clean = (key or "").strip()
    if not clean:
        return False
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return False
        try:
            row = con.execute(
                "SELECT 1 FROM issued_keys WHERE key_hash = ? LIMIT 1",
                (key_digest(clean),),
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False
        finally:
            con.close()


def verify_issued_key(key: str, *, base_url: str | None = None, timeout: float = 8.0) -> dict[str, Any]:
    """Check a prize key against the local store or the hosted win-page service."""

    clean = (key or "").strip()
    if not clean:
        return {"issued": False, "source": "none", "reachable": True, "error": "Пустой ключ."}
    if is_issued_key(clean):
        return {"issued": True, "source": "local", "reachable": True, "error": ""}
    base = (base_url or os.environ.get("VORTEX_PRIZE_VERIFY_URL") or coupon_url() or "").strip().rstrip("/")
    if not base:
        return {
            "issued": False,
            "source": "none",
            "reachable": False,
            "error": "Страница выдачи купона не настроена (нет URL туннеля).",
        }
    url = base if base.endswith("/api/prize/verify") else base + "/api/prize/verify"
    try:
        import requests

        response = requests.post(url, json={"hash": key_digest(clean)}, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        return {
            "issued": bool(isinstance(data, dict) and data.get("issued")),
            "source": "remote",
            "reachable": True,
            "error": "",
        }
    except Exception as exc:
        return {"issued": False, "source": "remote", "reachable": False, "error": str(exc)[:240]}


def mark_key_activated(key: str) -> bool:
    clean = (key or "").strip()
    if not clean:
        return False
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return False
        try:
            cur = con.execute(
                "UPDATE issued_keys SET activated_at = ? WHERE key_hash = ?",
                (time.time(), key_digest(clean)),
            )
            return cur.rowcount > 0
        except sqlite3.Error:
            return False
        finally:
            con.close()


def prize_stats() -> dict[str, Any]:
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return {"issued": 0, "activated": 0, "coupons": 0}
        try:
            issued = con.execute("SELECT COUNT(*) FROM issued_keys").fetchone()[0]
            activated = con.execute(
                "SELECT COUNT(*) FROM issued_keys WHERE activated_at IS NOT NULL"
            ).fetchone()[0]
            coupons = con.execute("SELECT COUNT(*) FROM coupons").fetchone()[0]
            return {"issued": int(issued), "activated": int(activated), "coupons": int(coupons)}
        except sqlite3.Error:
            return {"issued": 0, "activated": 0, "coupons": 0}
        finally:
            con.close()
