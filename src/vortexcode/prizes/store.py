"""Persistent store for prize coupons, devices and issued key digests."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from vortexcode import REPO_ROOT

_LOCK = threading.RLock()
DEFAULT_COUPON_TTL = 600.0
MAX_COUPONS_PER_HOUR = 5
DEFAULT_PRIZE_VALID_DAYS = 30.0
_REMOTE_SYNC_COOLDOWN = 20.0
_last_remote_sync = 0.0
DEFAULT_REMOTE_SSH = "ronimakaroni@192.168.8.75"
DEFAULT_REMOTE_PRIZE_DIR = "vortexcode-prizes"


def prize_valid_days() -> float:
    raw = (os.environ.get("VORTEX_PRIZE_VALID_DAYS") or "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return DEFAULT_PRIZE_VALID_DAYS


def prize_valid_seconds() -> float:
    return prize_valid_days() * 86400.0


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


def remote_tunnel_url(timeout: float = 5.0) -> str:
    """Read the live tunnel URL from the prize service host over SSH (best effort)."""

    if (os.environ.get("VORTEX_PRIZE_REMOTE_SYNC") or "1").strip().lower() in ("0", "false", "no", "off"):
        return ""
    remote = (os.environ.get("VORTEX_REMOTE_SSH") or DEFAULT_REMOTE_SSH).strip()
    remote_dir = (os.environ.get("VORTEX_REMOTE_DIR") or DEFAULT_REMOTE_PRIZE_DIR).strip()
    if not remote:
        return ""
    cmd = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={max(1, int(timeout))}",
        "-o",
        "StrictHostKeyChecking=accept-new",
        remote,
        f'cat "$HOME/{remote_dir}/.vortex_memory/prize_tunnel_url.txt" 2>/dev/null',
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith(("http://", "https://")):
            return line.rstrip("/")
    return ""


def probe_coupon_url(url: str, timeout: float = 4.0) -> bool:
    clean = (url or "").strip().rstrip("/")
    if not clean:
        return False
    try:
        import requests

        response = requests.get(f"{clean}/healthz", timeout=timeout)
        if response.status_code != 200:
            return False
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        return not (isinstance(payload, dict) and payload.get("ok") is False)
    except Exception:
        return False


def save_coupon_url(url: str) -> bool:
    clean = (url or "").strip().rstrip("/")
    if not clean.startswith(("http://", "https://")):
        return False
    path = tunnel_url_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(clean + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def sync_coupon_url(force: bool = False, timeout: float = 5.0) -> str:
    """Find the live prize API URL when the local copy is missing or stale."""

    global _last_remote_sync
    current = coupon_url()
    if current and not force and probe_coupon_url(current, timeout=min(3.0, timeout)):
        return current
    now = time.time()
    if not force and (now - _last_remote_sync) < _REMOTE_SYNC_COOLDOWN:
        return current
    _last_remote_sync = now
    candidates: list[str] = []
    remote = remote_tunnel_url(timeout=timeout)
    if remote:
        candidates.append(remote)
    for root in (REPO_ROOT / ".vortex_memory", *sorted(REPO_ROOT.parent.glob("vortex-code-main*/.vortex_memory"))):
        try:
            value = (root / "prize_tunnel_url.txt").read_text(encoding="utf-8").strip().splitlines()[0].strip()
        except (OSError, IndexError):
            continue
        if value.startswith(("http://", "https://")):
            candidates.append(value.rstrip("/"))
    for candidate in candidates:
        if candidate == current:
            continue
        if probe_coupon_url(candidate, timeout=timeout):
            save_coupon_url(candidate)
            return candidate
    return current


def _resolve_verify_base(base_url: str | None) -> str:
    base = (base_url or os.environ.get("VORTEX_PRIZE_VERIFY_URL") or coupon_url() or "").strip()
    if not base:
        base = sync_coupon_url()
    return base.rstrip("/")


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
                    issued_key_hash TEXT NOT NULL DEFAULT '',
                    device_id TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS issued_keys (
                    key_hash TEXT PRIMARY KEY,
                    coupon_id TEXT NOT NULL,
                    issued_at REAL NOT NULL,
                    activated_at REAL,
                    expires_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    last_coupon_at REAL NOT NULL DEFAULT 0,
                    coupon_count INTEGER NOT NULL DEFAULT 0,
                    key_issued INTEGER NOT NULL DEFAULT 0,
                    blocked INTEGER NOT NULL DEFAULT 0,
                    blocked_reason TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_issued_coupon ON issued_keys(coupon_id);
                CREATE INDEX IF NOT EXISTS idx_devices_fingerprint ON devices(fingerprint);
                """
            )
            coupon_cols = {row[1] for row in con.execute("PRAGMA table_info(coupons)")}
            if "issued_key_hash" not in coupon_cols:
                con.execute("ALTER TABLE coupons ADD COLUMN issued_key_hash TEXT NOT NULL DEFAULT ''")
            if "device_id" not in coupon_cols:
                con.execute("ALTER TABLE coupons ADD COLUMN device_id TEXT NOT NULL DEFAULT ''")
            key_cols = {row[1] for row in con.execute("PRAGMA table_info(issued_keys)")}
            if "expires_at" not in key_cols:
                con.execute("ALTER TABLE issued_keys ADD COLUMN expires_at REAL NOT NULL DEFAULT 0")
        finally:
            con.close()


# --------------------------------------------------------------------- devices
def get_device(device_id: str) -> dict[str, Any] | None:
    clean = (device_id or "").strip()
    if not clean:
        return None
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return None
        try:
            row = con.execute("SELECT * FROM devices WHERE id = ? LIMIT 1", (clean,)).fetchone()
            return dict(row) if row else None
        except sqlite3.Error:
            return None
        finally:
            con.close()


def get_device_by_fingerprint(fingerprint: str) -> dict[str, Any] | None:
    clean = (fingerprint or "").strip()
    if not clean:
        return None
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return None
        try:
            row = con.execute(
                "SELECT * FROM devices WHERE fingerprint = ? "
                "ORDER BY blocked DESC, key_issued DESC, last_seen_at DESC LIMIT 1",
                (clean,),
            ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error:
            return None
        finally:
            con.close()


def create_device(device_id: str, fingerprint: str = "") -> dict[str, Any]:
    ensure_schema()
    now = time.time()
    clean_id = (device_id or "").strip() or f"dev_{secrets.token_urlsafe(18)}"
    with _LOCK:
        con = _connect(create=True)
        assert con is not None
        try:
            con.execute(
                "INSERT OR IGNORE INTO devices(id, fingerprint, created_at, last_seen_at) VALUES (?, ?, ?, ?)",
                (clean_id, (fingerprint or "")[:128], now, now),
            )
            row = con.execute("SELECT * FROM devices WHERE id = ? LIMIT 1", (clean_id,)).fetchone()
            if row is not None and fingerprint and not row["fingerprint"]:
                con.execute("UPDATE devices SET fingerprint = ? WHERE id = ?", (fingerprint[:128], clean_id))
                row = con.execute("SELECT * FROM devices WHERE id = ? LIMIT 1", (clean_id,)).fetchone()
            return dict(row) if row else {
                "id": clean_id,
                "fingerprint": fingerprint[:128],
                "created_at": now,
                "last_seen_at": now,
                "last_coupon_at": 0.0,
                "coupon_count": 0,
                "key_issued": 0,
                "blocked": 0,
                "blocked_reason": "",
            }
        finally:
            con.close()


def touch_device(device_id: str) -> None:
    clean = (device_id or "").strip()
    if not clean:
        return
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return
        try:
            con.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (time.time(), clean))
        except sqlite3.Error:
            pass
        finally:
            con.close()


def device_blocked(device: dict[str, Any] | None) -> tuple[bool, str]:
    if not device:
        return False, ""
    if int(device.get("key_issued") or 0) > 0:
        return True, "Призовой ключ уже выдан на это устройство. Повторное получение недоступно."
    if int(device.get("blocked") or 0) > 0:
        reason = str(device.get("blocked_reason") or "").strip()
        if reason == "too_many_coupons":
            return True, "Слишком много запросов купонов с этого устройства. Устройство заблокировано."
        return True, "Устройство заблокировано для получения призовых купонов."
    return False, ""


def register_coupon_for_device(device_id: str, limit_per_hour: int = MAX_COUPONS_PER_HOUR) -> dict[str, Any]:
    """Count a new coupon for a device and block it when the hourly limit is exceeded."""

    clean = (device_id or "").strip()
    if not clean:
        return {"allowed": True}
    now = time.time()
    window = now - 3600.0
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return {"allowed": True}
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM devices WHERE id = ? LIMIT 1", (clean,)).fetchone()
            if row is None:
                con.execute("ROLLBACK")
                return {"allowed": True}
            blocked, reason = device_blocked(dict(row))
            if blocked:
                con.execute("ROLLBACK")
                return {"allowed": False, "blocked": True, "reason": reason}
            recent = con.execute(
                "SELECT COUNT(*) AS n FROM coupons WHERE device_id = ? AND created_at >= ?",
                (clean, window),
            ).fetchone()["n"]
            if int(recent) >= max(1, int(limit_per_hour)):
                con.execute(
                    "UPDATE devices SET blocked = 1, blocked_reason = 'too_many_coupons' WHERE id = ?",
                    (clean,),
                )
                con.execute("COMMIT")
                return {
                    "allowed": False,
                    "blocked": True,
                    "reason": "Слишком много запросов купонов с этого устройства. Устройство заблокировано.",
                }
            con.execute(
                "UPDATE devices SET coupon_count = coupon_count + 1, last_coupon_at = ?, last_seen_at = ? WHERE id = ?",
                (now, now, clean),
            )
            con.execute("COMMIT")
            return {"allowed": True, "blocked": False, "reason": ""}
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return {"allowed": True, "blocked": False, "reason": ""}
        finally:
            con.close()


def mark_device_key_issued(device_id: str) -> None:
    clean = (device_id or "").strip()
    if not clean:
        return
    now = time.time()
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return
        try:
            con.execute(
                "UPDATE devices SET key_issued = 1, blocked = 1, blocked_reason = 'key_issued', last_seen_at = ? WHERE id = ?",
                (now, clean),
            )
        except sqlite3.Error:
            pass
        finally:
            con.close()


# --------------------------------------------------------------------- coupons
def create_coupon(ttl_seconds: float = DEFAULT_COUPON_TTL, device_id: str = "") -> str:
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
                "INSERT INTO coupons(id, created_at, expires_at, device_id) VALUES (?, ?, ?, ?)",
                (coupon_id, now, now + ttl, (device_id or "")[:128]),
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


def claim_coupon(coupon_id: str, device_id: str | None = None) -> dict[str, Any]:
    """Consume a one-time coupon. Returns ``{ok, error, device_id}``."""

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
                "SELECT created_at, expires_at, claimed_at, device_id FROM coupons WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if row is None:
                con.execute("ROLLBACK")
                return {"ok": False, "error": "Купон не найден. Получите новый купон на странице выдачи."}
            bound_device = str(row["device_id"] or "")
            if device_id is not None and bound_device and bound_device != str(device_id):
                con.execute("ROLLBACK")
                return {"ok": False, "error": "Купон привязан к другому устройству."}
            if row["claimed_at"] is not None:
                con.execute("ROLLBACK")
                return {"ok": False, "error": "Этот купон уже использован. Получите новый купон."}
            if float(row["expires_at"]) < now:
                con.execute("ROLLBACK")
                return {"ok": False, "error": "Срок действия купона истёк. Получите новый купон."}
            con.execute("UPDATE coupons SET claimed_at = ? WHERE id = ?", (now, clean_id))
            con.execute("COMMIT")
            return {"ok": True, "device_id": bound_device}
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()


# ----------------------------------------------------------------- issued keys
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


def get_issued_key(key: str) -> dict[str, Any] | None:
    clean = (key or "").strip()
    if not clean:
        return None
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return None
        try:
            try:
                row = con.execute(
                    "SELECT key_hash, coupon_id, issued_at, activated_at, expires_at FROM issued_keys WHERE key_hash = ? LIMIT 1",
                    (key_digest(clean),),
                ).fetchone()
            except sqlite3.OperationalError:
                # Older databases without the one-month expiry column.
                row = con.execute(
                    "SELECT key_hash, coupon_id, issued_at, activated_at FROM issued_keys WHERE key_hash = ? LIMIT 1",
                    (key_digest(clean),),
                ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error:
            return None
        finally:
            con.close()


def is_issued_key(key: str) -> bool:
    return get_issued_key(key) is not None


def verify_issued_key(key: str, *, base_url: str | None = None, timeout: float = 8.0) -> dict[str, Any]:
    """Check a prize key against the local store or the hosted win-page service."""

    clean = (key or "").strip()
    if not clean:
        return {"issued": False, "activated": False, "source": "none", "reachable": True, "error": "Пустой ключ."}
    local = get_issued_key(clean)
    if local is not None:
        expires_at = float(local.get("expires_at") or 0.0)
        return {
            "issued": True,
            "activated": local.get("activated_at") is not None,
            "expires_at": expires_at,
            "expired": bool(expires_at and time.time() >= expires_at),
            "source": "local",
            "reachable": True,
            "error": "",
        }
    base = _resolve_verify_base(base_url)
    if not base:
        return {
            "issued": False,
            "activated": False,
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
        expires_at = float(data.get("expires_at") or 0.0) if isinstance(data, dict) else 0.0
        return {
            "issued": bool(isinstance(data, dict) and data.get("issued")),
            "activated": bool(isinstance(data, dict) and data.get("activated")),
            "expires_at": expires_at,
            "expired": bool(isinstance(data, dict) and (data.get("expired") or (expires_at and time.time() >= expires_at))),
            "source": "remote",
            "reachable": True,
            "error": "",
        }
    except Exception as exc:
        return {
            "issued": False,
            "activated": False,
            "expires_at": 0.0,
            "expired": False,
            "source": "remote",
            "reachable": False,
            "error": str(exc)[:240],
        }


def consume_issued_key(key: str, *, base_url: str | None = None, timeout: float = 8.0) -> dict[str, Any]:
    """Atomically mark a prize key as used (only one activation is allowed)."""

    clean = (key or "").strip()
    if not clean:
        return {"ok": False, "issued": False, "already_used": False, "source": "none", "reachable": True, "error": "Пустой ключ."}
    digest = key_digest(clean)
    ensure_schema()
    with _LOCK:
        con = _connect(create=False)
        if con is not None:
            try:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute(
                    "SELECT activated_at, expires_at FROM issued_keys WHERE key_hash = ? LIMIT 1",
                    (digest,),
                ).fetchone()
                if row is not None:
                    if row["activated_at"] is not None:
                        con.execute("ROLLBACK")
                        return {
                            "ok": False,
                            "issued": True,
                            "already_used": True,
                            "expires_at": float(row["expires_at"] or 0.0),
                            "source": "local",
                            "reachable": True,
                            "error": "Ключ уже был использован.",
                        }
                    activated_at = time.time()
                    expires_at = activated_at + prize_valid_seconds()
                    con.execute(
                        "UPDATE issued_keys SET activated_at = ?, expires_at = ? WHERE key_hash = ? AND activated_at IS NULL",
                        (activated_at, expires_at, digest),
                    )
                    con.execute("COMMIT")
                    return {
                        "ok": True,
                        "issued": True,
                        "already_used": False,
                        "expires_at": expires_at,
                        "valid_days": prize_valid_days(),
                        "source": "local",
                        "reachable": True,
                        "error": "",
                    }
                con.execute("ROLLBACK")
            except sqlite3.Error:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            finally:
                con.close()
    base = _resolve_verify_base(base_url)
    if not base:
        return {
            "ok": False,
            "issued": False,
            "already_used": False,
            "source": "none",
            "reachable": False,
            "error": "Страница выдачи купона не настроена (нет URL туннеля).",
        }
    url = base if base.endswith("/api/prize/activate") else base + "/api/prize/activate"
    try:
        import requests

        response = requests.post(url, json={"hash": digest}, timeout=timeout)
        response.raise_for_status()
        data = response.json() if isinstance(response.json(), dict) else {}
        ok = bool(data.get("ok"))
        expires_at = float(data.get("expires_at") or 0.0)
        if ok and not expires_at:
            # Servers without expiry metadata still grant the standard 30-day term.
            expires_at = time.time() + prize_valid_seconds()
        return {
            "ok": ok,
            "issued": bool(data.get("issued", True)),
            "already_used": bool(data.get("already_used")),
            "expires_at": expires_at,
            "valid_days": prize_valid_days(),
            "source": "remote",
            "reachable": True,
            "error": "" if ok else str(data.get("error") or "Ключ уже использован или не выдан."),
        }
    except Exception as exc:
        return {
            "ok": False,
            "issued": False,
            "already_used": False,
            "expires_at": 0.0,
            "source": "remote",
            "reachable": False,
            "error": str(exc)[:240],
        }


def mark_key_activated(key: str) -> bool:
    clean = (key or "").strip()
    if not clean:
        return False
    with _LOCK:
        con = _connect(create=False)
        if con is None:
            return False
        try:
            now = time.time()
            cur = con.execute(
                "UPDATE issued_keys SET activated_at = ?, expires_at = ? WHERE key_hash = ? AND activated_at IS NULL",
                (now, now + prize_valid_seconds(), key_digest(clean)),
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
            return {"issued": 0, "activated": 0, "coupons": 0, "blocked_devices": 0}
        try:
            issued = con.execute("SELECT COUNT(*) FROM issued_keys").fetchone()[0]
            activated = con.execute(
                "SELECT COUNT(*) FROM issued_keys WHERE activated_at IS NOT NULL"
            ).fetchone()[0]
            coupons = con.execute("SELECT COUNT(*) FROM coupons").fetchone()[0]
            try:
                blocked = con.execute("SELECT COUNT(*) FROM devices WHERE blocked = 1").fetchone()[0]
            except sqlite3.Error:
                blocked = 0
            return {
                "issued": int(issued),
                "activated": int(activated),
                "coupons": int(coupons),
                "blocked_devices": int(blocked),
            }
        except sqlite3.Error:
            return {"issued": 0, "activated": 0, "coupons": 0, "blocked_devices": 0}
        finally:
            con.close()
