"""Resumable, observable GGUF download manager.

Features: real HTTP progress (speed, ETA, remaining bytes), pause/resume via
HTTP ``Range``, cancellation, retries with resume, size and GGUF magic checks,
SHA-256 recording and persistence across restarts.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests

from . import paths

GGUF_MAGIC = b"GGUF"
_ALLOWED_HOST_SUFFIXES = (
    "huggingface.co",
    "hf.co",
)
_TRUTHY = {"1", "true", "yes", "on"}


class DownloadError(RuntimeError):
    """Raised when a download cannot be started or verified."""


@dataclass
class DownloadTask:
    id: str
    model_id: str
    model_name: str
    quant: str
    url: str
    filename: str
    dest: str
    total_bytes: int = 0
    downloaded_bytes: int = 0
    status: str = "pending"
    error: str = ""
    speed_bps: float = 0.0
    eta_seconds: float | None = None
    sha256: str = ""
    sha256_expected: str = ""
    etag: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    attempts: int = 0

    @property
    def part_path(self) -> Path:
        return Path(self.dest).with_name(Path(self.dest).name + ".part")

    @property
    def progress(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(1.0, self.downloaded_bytes / self.total_bytes)

    @property
    def remaining_bytes(self) -> int:
        return max(0, self.total_bytes - self.downloaded_bytes)

    @property
    def active(self) -> bool:
        return self.status in {"pending", "downloading", "verifying"}

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["progress"] = round(self.progress, 4)
        data["remaining_bytes"] = self.remaining_bytes
        data["size_gb"] = round(self.total_bytes / 1024**3, 2) if self.total_bytes else 0.0
        data["downloaded_gb"] = round(self.downloaded_bytes / 1024**3, 2)
        return data


def _env_allow_private() -> bool:
    return os.environ.get("VORTEX_DOWNLOAD_ALLOW_PRIVATE", "").strip().lower() in _TRUTHY


def validate_download_url(url: str, allowed_hosts: tuple[str, ...] | None = None, allow_http: bool = False, allow_private: bool = False) -> str:
    """Reject non-HTTPS URLs, unknown hosts and private network targets (SSRF)."""

    parsed = urlparse((url or "").strip())
    if parsed.scheme not in (("http", "https") if allow_http else ("https",)):
        raise DownloadError("Разрешены только HTTPS-загрузки с проверенных источников.")
    host = (parsed.hostname or "").lower().strip(".")
    if not host:
        raise DownloadError("URL загрузки не содержит хост.")
    suffixes = allowed_hosts or _ALLOWED_HOST_SUFFIXES
    if not any(host == suffix or host.endswith("." + suffix) for suffix in suffixes):
        raise DownloadError(f"Источник загрузки не разрешён: {host}.")
    if not allow_private and not _env_allow_private():
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
        except OSError:
            infos = []
        for info in infos:
            address = info[4][0]
            try:
                ip = ipaddress.ip_address(address)
            except ValueError:
                continue
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                raise DownloadError(f"Источник указывает на приватный IP ({address}); загрузка заблокирована.")
    return url


def _safe_component(value: str, fallback: str = "model") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (value or "").strip()).strip(".-")
    return cleaned[:120] or fallback


class DownloadManager:
    """Threaded download manager with pause/resume/cancel and integrity checks."""

    def __init__(
        self,
        models_dir: Path | None = None,
        state_file: Path | None = None,
        allowed_hosts: tuple[str, ...] | None = None,
        allow_http: bool = False,
        allow_private: bool = False,
        on_complete: Callable[[DownloadTask], None] | None = None,
        on_error: Callable[[DownloadTask, str], None] | None = None,
    ) -> None:
        self.models_dir = (models_dir or paths.default_models_dir()).resolve()
        self.state_file = state_file or paths.download_state_file()
        self.allowed_hosts = allowed_hosts
        self.allow_http = allow_http
        self.allow_private = allow_private
        self.on_complete = on_complete
        self.on_error = on_error
        self._lock = threading.RLock()
        self._tasks: dict[str, DownloadTask] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._pause: dict[str, threading.Event] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._speed_samples: dict[str, list[tuple[float, int]]] = {}
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for item in raw.get("tasks", []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            try:
                task = DownloadTask(**{k: v for k, v in item.items() if k in DownloadTask.__dataclass_fields__})
            except TypeError:
                continue
            if task.status in {"downloading", "verifying"}:
                task.status = "paused"
                task.speed_bps = 0.0
                task.eta_seconds = None
            if task.status != "completed" and Path(task.dest).exists() and not task.part_path.exists():
                task.status = "completed"
                task.downloaded_bytes = Path(task.dest).stat().st_size
                task.total_bytes = task.total_bytes or task.downloaded_bytes
                task.finished_at = task.finished_at or time.time()
            if task.status == "paused" and task.part_path.exists() and not task.downloaded_bytes:
                task.downloaded_bytes = task.part_path.stat().st_size
            self._tasks[task.id] = task
        self._save_state()

    def _save_state(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {"updated_at": time.time(), "tasks": [t.to_dict() for t in self._tasks.values()]}
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def list_tasks(self, active_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            tasks = sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)
            if active_only:
                tasks = [t for t in tasks if t.active]
            return [t.to_dict() for t in tasks]

    def get(self, task_id: str) -> DownloadTask | None:
        with self._lock:
            return self._tasks.get(task_id)

    def by_model(self, model_id: str) -> list[DownloadTask]:
        with self._lock:
            return [t for t in self._tasks.values() if t.model_id == model_id]

    def start(
        self,
        model_id: str,
        model_name: str,
        quant: str,
        filename: str,
        url: str,
        total_bytes: int = 0,
    ) -> DownloadTask:
        validate_download_url(url, allowed_hosts=self.allowed_hosts, allow_http=self.allow_http, allow_private=self.allow_private)
        safe_model = _safe_component(model_id)
        safe_name = _safe_component(filename, fallback="model.gguf")
        target_dir = self.models_dir / safe_model
        if not paths.is_inside(target_dir, self.models_dir):
            raise DownloadError("Недопустимый путь модели.")
        target = target_dir / safe_name
        with self._lock:
            for existing in self._tasks.values():
                if existing.model_id == model_id and existing.quant == quant:
                    if existing.status == "completed" and Path(existing.dest).exists():
                        return existing
                    if existing.active:
                        raise DownloadError(f"Загрузка {model_name} уже выполняется.")
            task_id = f"{safe_model}-{_safe_component(quant, 'q')}-{int(time.time() * 1000) % 10_000_000}"
            task = DownloadTask(
                id=task_id,
                model_id=model_id,
                model_name=model_name,
                quant=quant,
                url=url,
                filename=safe_name,
                dest=str(target),
                total_bytes=int(total_bytes or 0),
            )
            if target.exists() and not task.part_path.exists():
                size = target.stat().st_size
                if size > 0 and (not total_bytes or size == total_bytes):
                    task.status = "completed"
                    task.downloaded_bytes = size
                    task.total_bytes = int(total_bytes or size)
                    task.finished_at = time.time()
                    self._tasks[task.id] = task
                    self._save_state()
                    return task
            self._tasks[task.id] = task
            self._pause[task.id] = threading.Event()
            self._cancel[task.id] = threading.Event()
            self._save_state()
        self._spawn(task)
        return task

    def _spawn(self, task: DownloadTask) -> None:
        with self._lock:
            thread = self._threads.get(task.id)
            if thread and thread.is_alive():
                return
            self._pause.setdefault(task.id, threading.Event())
            self._cancel.setdefault(task.id, threading.Event())
            self._pause[task.id].clear()
            self._cancel[task.id].clear()
            task.status = "downloading"
            task.error = ""
            task.updated_at = time.time()
            thread = threading.Thread(target=self._run, args=(task.id,), name=f"vortex-download-{task.id}", daemon=True)
            self._threads[task.id] = thread
            thread.start()

    def pause(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or not task.active:
                return False
            self._pause.setdefault(task_id, threading.Event()).set()
            task.status = "paused"
            task.speed_bps = 0.0
            task.eta_seconds = None
            task.updated_at = time.time()
            return True

    def resume(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or task.status not in {"paused", "failed"}:
                return False
            if task.part_path.exists():
                task.downloaded_bytes = task.part_path.stat().st_size
            task.error = ""
            self._spawn(task)
            return True

    def cancel(self, task_id: str, remove_partial: bool = True) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return False
            self._cancel.setdefault(task_id, threading.Event()).set()
            self._pause.setdefault(task_id, threading.Event()).set()
            task.status = "cancelled"
            task.speed_bps = 0.0
            task.eta_seconds = None
            task.updated_at = time.time()
        if remove_partial:
            try:
                task.part_path.unlink(missing_ok=True)
            except OSError:
                pass
        self._save_state()
        return True

    def retry(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or task.status != "failed":
                return False
            if task.part_path.exists():
                task.downloaded_bytes = task.part_path.stat().st_size
            self._spawn(task)
            return True

    def forget(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return False
            if task.active:
                self.cancel(task_id)
            self._tasks.pop(task_id, None)
            self._pause.pop(task_id, None)
            self._cancel.pop(task_id, None)
            self._speed_samples.pop(task_id, None)
        self._save_state()
        return True

    def delete_model_files(self, model_id: str) -> bool:
        safe = _safe_component(model_id)
        target = (self.models_dir / safe).resolve()
        if not paths.is_inside(target, self.models_dir) or target == self.models_dir:
            raise DownloadError("Недопустимый путь удаления модели.")
        removed = False
        if target.is_dir():
            for child in sorted(target.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                try:
                    if child.is_file() or child.is_symlink():
                        child.unlink()
                    elif child.is_dir():
                        child.rmdir()
                except OSError:
                    pass
            try:
                target.rmdir()
                removed = True
            except OSError:
                removed = target.exists()
        return removed

    def _probe(self, task: DownloadTask) -> tuple[int, str, str]:
        response = requests.head(
            task.url,
            allow_redirects=True,
            timeout=30,
            headers={"User-Agent": "VortexCode-ModelCenter/1.0"},
        )
        response.raise_for_status()
        final_url = response.url
        validate_download_url(final_url, allowed_hosts=self.allowed_hosts, allow_http=self.allow_http, allow_private=self.allow_private)
        size = int(response.headers.get("Content-Length") or 0)
        etag = response.headers.get("ETag", "")
        linked_etag = response.headers.get("X-Linked-Etag", "") or response.headers.get("x-linked-etag", "")
        if size <= 0:
            with requests.get(
                task.url,
                stream=True,
                timeout=30,
                headers={"Range": "bytes=0-0", "User-Agent": "VortexCode-ModelCenter/1.0"},
            ) as probe:
                content_range = probe.headers.get("Content-Range", "")
                match = re.search(r"/(\d+)$", content_range)
                if match:
                    size = int(match.group(1))
                elif probe.headers.get("Content-Length"):
                    size = int(probe.headers["Content-Length"])
                linked_etag = linked_etag or probe.headers.get("X-Linked-Etag", "") or probe.headers.get("x-linked-etag", "")
        return size, etag, linked_etag

    def _run(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            return
        dest = Path(task.dest)
        part = task.part_path
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if task.total_bytes <= 0:
                size, etag, linked_etag = self._probe(task)
                with self._lock:
                    task.total_bytes = size
                    task.etag = etag
                    if linked_etag:
                        task.sha256_expected = linked_etag.strip().strip('"').lower()
                    task.updated_at = time.time()
                if size <= 0:
                    raise DownloadError("Сервер не сообщил размер файла; загрузка невозможна.")
            max_gb = self._max_download_gb()
            if max_gb and task.total_bytes / 1024**3 > max_gb > 0:
                raise DownloadError(
                    f"Размер файла {task.total_bytes / 1024**3:.1f} ГБ превышает лимит {max_gb:.1f} ГБ в настройках."
                )
            if task.downloaded_bytes and not part.exists():
                task.downloaded_bytes = 0
            attempts = 0
            while attempts < 3:
                attempts += 1
                with self._lock:
                    task.attempts = attempts
                try:
                    self._download_once(task, part)
                    break
                except _PausedOrCancelled:
                    return
                except (requests.RequestException, OSError, DownloadError) as exc:
                    if self._cancel.get(task_id, threading.Event()).is_set():
                        return
                    if self._pause.get(task_id, threading.Event()).is_set():
                        return
                    if attempts >= 3:
                        raise
                    with self._lock:
                        task.status = "downloading"
                        task.error = f"Повтор после ошибки: {exc}"
                        task.updated_at = time.time()
                        if part.exists():
                            task.downloaded_bytes = part.stat().st_size
                    time.sleep(min(15.0, 2.0 * attempts))
            if self._cancel.get(task_id, threading.Event()).is_set():
                return
            with self._lock:
                task.status = "verifying"
                task.updated_at = time.time()
            self._verify(task, part)
            with self._lock:
                os.replace(part, dest)
                task.downloaded_bytes = dest.stat().st_size
                task.total_bytes = max(task.total_bytes, task.downloaded_bytes)
                task.status = "completed"
                task.speed_bps = 0.0
                task.eta_seconds = 0.0
                task.finished_at = time.time()
                task.updated_at = time.time()
                task.error = ""
            self._save_state()
            if self.on_complete:
                try:
                    self.on_complete(task)
                except Exception:
                    pass
        except _PausedOrCancelled:
            return
        except Exception as exc:
            with self._lock:
                if self._cancel.get(task_id, threading.Event()).is_set():
                    task.status = "cancelled"
                else:
                    task.status = "failed"
                    task.error = str(exc)[:500]
                task.speed_bps = 0.0
                task.eta_seconds = None
                task.updated_at = time.time()
            self._save_state()
            if self.on_error:
                try:
                    self.on_error(task, str(exc))
                except Exception:
                    pass

    def _max_download_gb(self) -> float:
        try:
            from .settings import SettingsStore

            store = getattr(self, "_settings_store", None)
            if store is None:
                store = SettingsStore()
                self._settings_store = store
            return float(store.load().max_download_gb)
        except Exception:
            return 0.0

    def _download_once(self, task: DownloadTask, part: Path) -> None:
        existing = part.stat().st_size if part.exists() else 0
        if existing > task.total_bytes > 0:
            part.unlink(missing_ok=True)
            existing = 0
        headers = {"User-Agent": "VortexCode-ModelCenter/1.0", "Accept-Encoding": "identity"}
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
        timeout = (30, 120)
        with requests.get(task.url, stream=True, timeout=timeout, headers=headers) as response:
            if response.status_code == 416 and existing >= task.total_bytes > 0:
                task.downloaded_bytes = existing
                return
            response.raise_for_status()
            validate_download_url(response.url, allowed_hosts=self.allowed_hosts, allow_http=self.allow_http, allow_private=self.allow_private)
            mode = "ab" if existing > 0 and response.status_code == 206 else "wb"
            if mode == "wb":
                existing = 0
            linked_etag = response.headers.get("X-Linked-Etag", "") or response.headers.get("x-linked-etag", "")
            if linked_etag:
                with self._lock:
                    task.sha256_expected = linked_etag.strip().strip('"').lower()
            with self._lock:
                task.downloaded_bytes = existing
                task.status = "downloading"
                task.updated_at = time.time()
            samples: list[tuple[float, int]] = [(time.time(), existing)]
            self._speed_samples[task.id] = samples
            last_save = 0.0
            with open(part, mode) as handle:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if self._cancel.get(task.id, threading.Event()).is_set():
                        raise _PausedOrCancelled()
                    if self._pause.get(task.id, threading.Event()).is_set():
                        raise _PausedOrCancelled()
                    if not chunk:
                        continue
                    handle.write(chunk)
                    handle.flush()
                    now = time.time()
                    with self._lock:
                        task.downloaded_bytes += len(chunk)
                        task.updated_at = now
                        samples.append((now, task.downloaded_bytes))
                        cutoff = now - 5.0
                        while len(samples) > 2 and samples[0][0] < cutoff:
                            samples.pop(0)
                        first_t, first_b = samples[0]
                        if task.total_bytes and task.downloaded_bytes >= task.total_bytes:
                            task.eta_seconds = 0.0
                        elif now > first_t and task.downloaded_bytes > first_b:
                            speed = (task.downloaded_bytes - first_b) / (now - first_t)
                            task.speed_bps = speed
                            task.eta_seconds = task.remaining_bytes / speed if speed > 0 else None
                        else:
                            task.speed_bps = 0.0
                            task.eta_seconds = None
                    if now - last_save > 2.0:
                        last_save = now
                        self._save_state()

    def _verify(self, task: DownloadTask, part: Path) -> None:
        if not part.exists():
            raise DownloadError("Файл не был сохранён.")
        real_size = part.stat().st_size
        if task.total_bytes > 0 and real_size != task.total_bytes:
            raise DownloadError(
                f"Размер файла не совпал: ожидалось {task.total_bytes} байт, получено {real_size}. "
                "Нажмите Resume для докачки или Cancel и повторите."
            )
        with open(part, "rb") as handle:
            magic = handle.read(4)
        if magic != GGUF_MAGIC:
            raise DownloadError("Файл не является GGUF-моделью (неверная сигнатура).")
        hasher = hashlib.sha256()
        with open(part, "rb") as handle:
            while True:
                chunk = handle.read(4 * 1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
        digest = hasher.hexdigest()
        expected = (task.sha256_expected or "").strip().strip('"').lower()
        if expected and len(expected) == 64 and digest != expected:
            raise DownloadError(
                "Контрольная сумма SHA-256 не совпала с X-Linked-Etag Hugging Face. "
                "Файл повреждён — удалите его и скачайте заново."
            )
        with self._lock:
            task.sha256 = digest


class _PausedOrCancelled(Exception):
    pass
