"""Time-limited backup vault for computer-use and desktop changes.

Every backup gets its own manifest and expires automatically after 24 hours
(configurable per backup).  Expired or already-consumed backups are deleted;
a daemon thread runs periodic cleanup while VortexCode is running and startup
also cleans stale entries left by previous sessions.
"""

from __future__ import annotations

import re
import hashlib
import json
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_BACKUP_TTL_SECONDS = 24 * 60 * 60
DEFAULT_CLEANUP_INTERVAL_SECONDS = 300.0


def _iso(timestamp: float) -> str:
    try:
        return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return str(timestamp)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class BackupRecord:
    id: str
    label: str
    created_at: float
    expires_at: float
    ttl_seconds: float
    data: dict[str, Any] = field(default_factory=dict)
    files: list[dict[str, Any]] = field(default_factory=list)
    used_at: float | None = None
    directory: Path | None = None

    def expired(self, now: float | None = None) -> bool:
        return (time.time() if now is None else float(now)) >= self.expires_at

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "created_at": _iso(self.created_at),
            "expires_at": _iso(self.expires_at),
            "ttl_hours": round(self.ttl_seconds / 3600.0, 2),
            "used": self.used_at is not None,
            "files": len(self.files),
        }

    def manifest_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "ttl_seconds": self.ttl_seconds,
            "data": self.data,
            "files": self.files,
            "used_at": self.used_at,
        }


class BackupVault:
    """Stores backups with TTL and automatic cleanup."""

    def __init__(
        self,
        root: str | Path,
        *,
        ttl_seconds: float = DEFAULT_BACKUP_TTL_SECONDS,
        auto_cleanup: bool = True,
        cleanup_interval: float = DEFAULT_CLEANUP_INTERVAL_SECONDS,
        external_cleanup: bool = True,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.auto_cleanup = bool(auto_cleanup)
        self.external_cleanup = bool(external_cleanup)
        self.cleanup_interval = max(1.0, float(cleanup_interval))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.cleanup_expired()
        except Exception:
            pass
        if self.auto_cleanup:
            self._start_cleanup_thread()

    # ------------------------------------------------------------------ lifecycle
    def _start_cleanup_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._cleanup_loop,
                name="vortex-backup-vault-cleanup",
                daemon=True,
            )
            self._thread.start()

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(self.cleanup_interval):
            try:
                self.cleanup_expired()
            except Exception:
                pass

    def close(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.5)
        self._thread = None

    # ------------------------------------------------------------------ helpers
    def _manifest_path(self, directory: Path) -> Path:
        return directory / "manifest.json"

    def _load_directory(self, directory: Path) -> BackupRecord | None:
        manifest_path = self._manifest_path(directory)
        if not manifest_path.is_file():
            return None
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict) or not raw.get("id"):
            return None
        try:
            record = BackupRecord(
                id=str(raw["id"]),
                label=str(raw.get("label") or "backup"),
                created_at=float(raw.get("created_at") or 0.0),
                expires_at=float(raw.get("expires_at") or 0.0),
                ttl_seconds=float(raw.get("ttl_seconds") or self.ttl_seconds),
                data=raw.get("data") if isinstance(raw.get("data"), dict) else {},
                files=raw.get("files") if isinstance(raw.get("files"), list) else [],
                used_at=float(raw["used_at"]) if raw.get("used_at") is not None else None,
                directory=directory,
            )
        except (TypeError, ValueError):
            return None
        return record

    def _delete_directory(self, directory: Path) -> None:
        try:
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            pass

    def _schedule_external_cleanup(self, backup_id: str, directory: Path, ttl_seconds: float) -> None:
        """Best-effort systemd user timer so expiry works even if VortexCode is closed."""
        if not self.external_cleanup or not shutil.which("systemd-run"):
            return
        unit = f"vortex-backup-{re.sub(r'[^A-Za-z0-9_.-]', '-', backup_id)}"
        try:
            subprocess.run(
                [
                    "systemd-run",
                    "--user",
                    "--quiet",
                    "--collect",
                    "--unit",
                    unit,
                    "--on-active",
                    f"{max(1, int(ttl_seconds))}s",
                    "--timer-property=AccuracySec=1s",
                    "/bin/rm",
                    "-rf",
                    str(directory),
                ],
                capture_output=True,
                timeout=6,
                check=False,
            )
        except Exception:
            pass

    def _cancel_external_cleanup(self, backup_id: str) -> None:
        if not self.external_cleanup or not shutil.which("systemctl"):
            return
        unit = f"vortex-backup-{re.sub(r'[^A-Za-z0-9_.-]', '-', backup_id)}"
        try:
            subprocess.run(
                ["systemctl", "--user", "stop", f"{unit}.timer", f"{unit}.service"],
                capture_output=True,
                timeout=4,
                check=False,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------ public API
    def create(
        self,
        label: str,
        *,
        files: list[str | Path] | None = None,
        data: dict[str, Any] | None = None,
        ttl_seconds: float | None = None,
    ) -> BackupRecord:
        """Create a backup with a 24-hour default TTL."""
        self.cleanup_expired()
        now = time.time()
        ttl = max(1.0, float(self.ttl_seconds if ttl_seconds is None else ttl_seconds))
        backup_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        directory = self.root / backup_id
        files_dir = directory / "files"
        with self._lock:
            files_dir.mkdir(parents=True, exist_ok=True)
            entries: list[dict[str, Any]] = []
            for index, raw_source in enumerate(files or []):
                source = Path(raw_source).expanduser()
                entry: dict[str, Any] = {
                    "index": index,
                    "original_path": str(source),
                    "existed": False,
                }
                if source.is_file():
                    destination = files_dir / f"{index:03d}_{source.name}"
                    try:
                        shutil.copy2(source, destination)
                        entry.update(
                            {
                                "existed": True,
                                "backup_name": destination.name,
                                "bytes": destination.stat().st_size,
                                "sha256": _file_sha256(destination),
                            }
                        )
                    except OSError as exc:
                        entry["error"] = str(exc)
                entries.append(entry)

            record = BackupRecord(
                id=backup_id,
                label=str(label or "backup")[:200],
                created_at=now,
                expires_at=now + ttl,
                ttl_seconds=ttl,
                data=dict(data or {}),
                files=entries,
                used_at=None,
                directory=directory,
            )
            manifest = self._manifest_path(directory)
            manifest.write_text(
                json.dumps(record.manifest_payload(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self._schedule_external_cleanup(backup_id, directory, ttl)
        return record

    def get(self, backup_id: str) -> BackupRecord | None:
        clean = (backup_id or "").strip()
        if not clean or "/" in clean or "\\" in clean or ".." in clean:
            return None
        with self._lock:
            record = self._load_directory(self.root / clean)
            if record is None:
                return None
            if record.used_at is not None or record.expired():
                self._delete_directory(self.root / clean)
                return None
            return record

    def list(self) -> list[BackupRecord]:
        records: list[BackupRecord] = []
        if not self.root.is_dir():
            return records
        for directory in self.root.iterdir():
            if not directory.is_dir():
                continue
            record = self._load_directory(directory)
            if record is None:
                continue
            if record.used_at is not None or record.expired():
                self._delete_directory(directory)
                continue
            records.append(record)
        records.sort(key=lambda item: item.created_at, reverse=True)
        return records

    def restore_files(self, backup_id: str) -> BackupRecord:
        record = self.get(backup_id)
        if record is None:
            raise FileNotFoundError(f"Backup not found or expired: {backup_id}")
        assert record.directory is not None
        files_dir = record.directory / "files"
        for entry in record.files:
            if not isinstance(entry, dict) or not entry.get("existed"):
                continue
            backup_name = entry.get("backup_name")
            original_raw = entry.get("original_path")
            if not backup_name or not original_raw:
                continue
            source = files_dir / str(backup_name)
            target = Path(str(original_raw)).expanduser()
            if not source.is_file():
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            except OSError:
                continue
        return record

    def mark_used(self, backup_id: str) -> None:
        record = self.get(backup_id)
        if record is None or record.directory is None:
            return
        record.used_at = time.time()
        try:
            self._manifest_path(record.directory).write_text(
                json.dumps(record.manifest_payload(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass
        self._delete_directory(record.directory)
        self._cancel_external_cleanup(record.id)

    # Alias for readability in callers
    consume = mark_used

    def cleanup_expired(self, now: float | None = None) -> list[str]:
        """Delete expired/used backups and return the removed backup IDs."""
        current = time.time() if now is None else float(now)
        removed: list[str] = []
        if not self.root.is_dir():
            return removed
        with self._lock:
            for directory in list(self.root.iterdir()):
                if not directory.is_dir():
                    continue
                record = self._load_directory(directory)
                if record is None:
                    # Remove orphaned/stale directories that have no valid manifest
                    try:
                        age = current - directory.stat().st_mtime
                    except OSError:
                        age = 0.0
                    if age >= self.ttl_seconds:
                        self._delete_directory(directory)
                    continue
                if record.used_at is not None or current >= record.expires_at:
                    removed.append(record.id)
                    self._delete_directory(directory)
        return removed
