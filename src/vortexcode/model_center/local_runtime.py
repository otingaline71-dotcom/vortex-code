"""Local inference runtime manager for llama.cpp and Ollama.

The manager discovers installed engines, starts and stops one server per model,
waits for real health checks, keeps an in-memory log ring buffer and never
re-loads a model that is already running.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from . import paths

MAX_LOG_LINES = 400


class RuntimeErrorVortex(RuntimeError):
    pass


@dataclass
class BackendInfo:
    name: str
    path: str = ""
    version: str = ""
    available: bool = False
    note: str = ""


@dataclass
class LocalServer:
    model_id: str
    model_name: str
    endpoint: str
    port: int
    process: subprocess.Popen[Any] | None
    engine: str
    pid: int = 0
    started_at: float = field(default_factory=time.time)
    log_file: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_name": self.model_name,
            "endpoint": self.endpoint,
            "port": self.port,
            "engine": self.engine,
            "pid": self.pid,
            "started_at": self.started_at,
            "alive": bool(self.process and self.process.poll() is None),
            "log_file": self.log_file,
        }


class LocalRuntimeManager:
    """Discover engines and manage llama.cpp/Ollama processes."""

    def __init__(self, models_dir: Path | None = None, settings_store: Any | None = None) -> None:
        self.models_dir = (models_dir or paths.default_models_dir()).resolve()
        self.settings_store = settings_store
        self._lock = threading.RLock()
        self._servers: dict[str, LocalServer] = {}
        self._logs: dict[str, deque[str]] = {}
        self._log_paths: dict[str, Path] = {}
        self._ollama_spawned = False
        self._backend_cache: list[BackendInfo] | None = None
        self._backend_at = 0.0

    def _settings(self):
        if self.settings_store is None:
            return None
        try:
            return self.settings_store.load()
        except Exception:
            return None

    def discover(self, refresh: bool = False) -> list[BackendInfo]:
        now = time.time()
        if not refresh and self._backend_cache is not None and now - self._backend_at < 60:
            return self._backend_cache
        backends: list[BackendInfo] = []
        candidates = [
            shutil.which(os.environ.get("VORTEX_LLAMA_SERVER", "")) or os.environ.get("VORTEX_LLAMA_SERVER", ""),
            shutil.which("llama-server") or "",
            str(Path.home() / ".vortexcode" / "runtime" / "llama.cpp" / "llama-server"),
            str(Path.home() / ".vortexcode" / "runtime" / "llama.cpp" / "build" / "bin" / "llama-server"),
            str(paths.runtime_dir() / "llama.cpp" / "llama-server"),
        ]
        llama_path = next((c for c in candidates if c and Path(c).is_file()), "")
        if llama_path:
            version = self._version([llama_path, "--version"])
            backends.append(BackendInfo("llama.cpp", llama_path, version, True))
        else:
            backends.append(
                BackendInfo(
                    "llama.cpp",
                    "",
                    "",
                    False,
                    "llama-server не найден. Установите в Model Center → Local Models → Install runtime.",
                )
            )
        ollama = shutil.which("ollama") or ""
        if ollama:
            backends.append(BackendInfo("Ollama", ollama, self._version([ollama, "--version"]), True))
        else:
            backends.append(BackendInfo("Ollama", "", "", False, "Ollama не найден (опционально)."))
        self._backend_cache = backends
        self._backend_at = now
        return backends

    def backend_status(self, refresh: bool = False) -> dict[str, Any]:
        backends = self.discover(refresh=refresh)
        with self._lock:
            running = [server.to_dict() for server in self._servers.values()]
        return {
            "backends": [
                {"name": b.name, "path": b.path, "version": b.version, "available": b.available, "note": b.note}
                for b in backends
            ],
            "preferred": (self._settings().local_backend if self._settings() else "auto"),
            "running": running,
            "models_dir": str(self.models_dir),
        }

    @staticmethod
    def _version(command: list[str]) -> str:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
            text = (result.stdout or "") + (result.stderr or "")
            for line in text.splitlines():
                if line.strip():
                    return line.strip()[:160]
        except (OSError, subprocess.SubprocessError):
            pass
        return ""

    def _find_llama_server(self) -> str:
        for backend in self.discover():
            if backend.name == "llama.cpp" and backend.available:
                return backend.path
        return ""

    def _find_ollama(self) -> str:
        for backend in self.discover():
            if backend.name == "Ollama" and backend.available:
                return backend.path
        return ""

    def endpoint_for(self, model_id: str) -> str | None:
        with self._lock:
            server = self._servers.get(model_id)
            if not server:
                return None
            if server.process is not None and server.process.poll() is not None:
                self._servers.pop(model_id, None)
                return None
            return server.endpoint

    def running(self) -> list[dict[str, Any]]:
        with self._lock:
            stale = [mid for mid, srv in self._servers.items() if srv.process is not None and srv.process.poll() is not None]
            for mid in stale:
                self._servers.pop(mid, None)
            return [srv.to_dict() for srv in self._servers.values()]

    def _free_port(self) -> int:
        settings = self._settings()
        preferred = int(getattr(settings, "llama_server_port", 0) or 0) if settings else 0
        if preferred > 0:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                try:
                    sock.bind(("127.0.0.1", preferred))
                    return preferred
                except OSError:
                    pass
        for port in range(18080, 18200):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                try:
                    sock.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    continue
        raise RuntimeErrorVortex("Не удалось найти свободный локальный порт для llama-server.")

    def _log(self, model_id: str, text: str) -> None:
        with self._lock:
            buffer = self._logs.setdefault(model_id, deque(maxlen=MAX_LOG_LINES))
            for line in (text or "").splitlines():
                if line.strip():
                    buffer.append(line.rstrip())
            path = self._log_paths.get(model_id)
            if path is not None:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with open(path, "a", encoding="utf-8") as handle:
                        handle.write(text)
                except OSError:
                    pass

    def logs(self, model_id: str, tail: int = 120) -> list[str]:
        with self._lock:
            buffer = self._logs.get(model_id)
            if not buffer:
                path = self._log_paths.get(model_id)
                if path and path.exists():
                    try:
                        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                        return lines[-tail:]
                    except OSError:
                        return []
                return []
            return list(buffer)[-tail:]

    def _spawn_reader(self, model_id: str, process: subprocess.Popen[Any]) -> None:
        def pump(stream: Any) -> None:
            try:
                for line in iter(stream.readline, ""):
                    self._log(model_id, line)
            except (OSError, ValueError):
                pass

        if process.stdout is not None:
            threading.Thread(target=pump, args=(process.stdout,), daemon=True).start()
        if process.stderr is not None:
            threading.Thread(target=pump, args=(process.stderr,), daemon=True).start()

    def _wait_health(self, endpoint: str, process: subprocess.Popen[Any], timeout: float, model_id: str) -> None:
        base = endpoint.removesuffix("/v1/chat/completions").rstrip("/")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                logs = "\n".join(self.logs(model_id, tail=20))
                raise RuntimeErrorVortex(f"Сервер завершился при загрузке модели (код {process.returncode}).\n{logs}")
            try:
                response = requests.get(f"{base}/health", timeout=2.0)
                if response.status_code < 500:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.75)
        raise RuntimeErrorVortex(f"Модель не загрузилась за {int(timeout)} с. Проверьте журнал модели.")

    def start_llama(
        self,
        model_id: str,
        model_name: str,
        model_path: Path,
        context: int = 8192,
        gpu_layers: int = -1,
    ) -> LocalServer:
        with self._lock:
            existing = self._servers.get(model_id)
            if existing and existing.process is not None and existing.process.poll() is None:
                return existing
        llama = self._find_llama_server()
        if not llama:
            raise RuntimeErrorVortex(
                "llama-server не найден. Установите его: Model Center → Local Models → Install runtime, "
                "или установите llama.cpp вручную и добавьте llama-server в PATH."
            )
        path = Path(model_path)
        if not path.is_file():
            raise RuntimeErrorVortex(f"Файл модели не найден: {path}")
        port = self._free_port()
        endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"
        log_path = paths.logs_dir() / f"local-{re.sub(r'[^A-Za-z0-9._-]+', '-', model_id)}.log"
        attempts: list[list[str]] = []
        base_args = [
            llama,
            "-m",
            str(path),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "-c",
            str(max(2048, int(context))),
        ]
        if gpu_layers >= 0:
            base_args += ["-ngl", str(gpu_layers)]
        with_jinja = [*base_args, "--jinja"]
        without_jinja = list(base_args)
        attempts = [with_jinja, without_jinja]
        last_error = ""
        for args in attempts:
            self._log(model_id, f"$ {shlex_join(args)}\n")
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "w", encoding="utf-8") as log_handle:
                log_handle.write(f"$ {shlex_join(args)}\n")
            try:
                process = subprocess.Popen(
                    args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    cwd=str(self.models_dir),
                    env=self._clean_env(),
                )
            except OSError as exc:
                last_error = str(exc)
                continue
            self._log_paths[model_id] = log_path
            self._spawn_reader(model_id, process)
            try:
                self._wait_health(endpoint, process, timeout=180.0, model_id=model_id)
            except RuntimeErrorVortex as exc:
                last_error = str(exc)
                try:
                    process.terminate()
                    process.wait(timeout=5)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass
                if args is with_jinja:
                    self._log(model_id, "Повтор запуска без --jinja (старая сборка llama.cpp).\n")
                    continue
                raise
            server = LocalServer(
                model_id=model_id,
                model_name=model_name,
                endpoint=endpoint,
                port=port,
                process=process,
                engine="llama.cpp",
                pid=process.pid,
                log_file=str(log_path),
            )
            with self._lock:
                self._servers[model_id] = server
            self._log(model_id, f"Сервер готов: {endpoint}\n")
            return server
        raise RuntimeErrorVortex(f"Не удалось запустить llama-server: {last_error or 'неизвестная ошибка'}")

    @staticmethod
    def _clean_env() -> dict[str, str]:
        env = dict(os.environ)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.pop("VORTEX_CONTROL_TOKEN", None)
        return env

    def _ensure_ollama_server(self) -> str:
        ollama = self._find_ollama()
        if not ollama:
            raise RuntimeErrorVortex("Ollama не установлен.")
        try:
            response = requests.get("http://127.0.0.1:11434/api/tags", timeout=2.0)
            if response.status_code < 500:
                return ollama
        except requests.RequestException:
            pass
        with self._lock:
            if self._ollama_spawned:
                return ollama
            process = subprocess.Popen(
                [ollama, "serve"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=self._clean_env(),
            )
            self._ollama_spawned = True
            self._spawn_reader("__ollama__", process)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                response = requests.get("http://127.0.0.1:11434/api/tags", timeout=2.0)
                if response.status_code < 500:
                    return ollama
            except requests.RequestException:
                pass
            time.sleep(0.5)
        raise RuntimeErrorVortex("Ollama не запустился за 20 секунд.")

    def start_ollama(self, model_id: str, model_name: str, model_path: Path) -> LocalServer:
        ollama = self._ensure_ollama_server()
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", model_name.lower()).strip("-") or "vortex-model"
        installed = self._ollama_list(ollama)
        if safe_name not in installed:
            modelfile = paths.runtime_dir() / f"Modelfile.{safe_name}"
            modelfile.write_text(f'FROM "{Path(model_path).resolve()}"\n', encoding="utf-8")
            result = subprocess.run(
                [ollama, "create", safe_name, "-f", str(modelfile)],
                capture_output=True,
                text=True,
                timeout=3600,
                check=False,
                env=self._clean_env(),
            )
            self._log(model_id, (result.stdout or "") + (result.stderr or ""))
            if result.returncode != 0:
                raise RuntimeErrorVortex(f"Ollama не смогла импортировать модель: {(result.stderr or result.stdout)[:400]}")
        endpoint = "http://127.0.0.1:11434/v1/chat/completions"
        server = LocalServer(
            model_id=model_id,
            model_name=safe_name,
            endpoint=endpoint,
            port=11434,
            process=None,
            engine="ollama",
            log_file="",
        )
        with self._lock:
            self._servers[model_id] = server
        return server

    @staticmethod
    def _ollama_list(ollama: str) -> set[str]:
        try:
            result = subprocess.run([ollama, "list"], capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.SubprocessError):
            return set()
        names = set()
        for line in (result.stdout or "").splitlines()[1:]:
            parts = line.split()
            if parts:
                names.add(parts[0])
        return names

    def start(self, model: Any) -> LocalServer:
        """Start a registered local model using the preferred available engine."""

        model_id = getattr(model, "id", "")
        path = Path(getattr(model, "path", "") or "")
        if not path.is_file():
            raise RuntimeErrorVortex(f"Файл модели не найден: {path}")
        config = dict(getattr(model, "config", {}) or {})
        settings = self._settings()
        preferred = (getattr(settings, "local_backend", "auto") if settings else "auto") or "auto"
        context = int(config.get("context") or (getattr(settings, "generation", None).num_ctx if settings and getattr(settings, "generation", None) else 8192) or 8192)
        gpu_layers = int(config.get("gpu_layers", getattr(settings, "gpu_layers", -1) if settings else -1))
        if gpu_layers < 0:
            estimate = config.get("gpu_layers_estimate")
            gpu_layers = int(estimate) if estimate is not None else -1
        engine = preferred
        if engine == "auto":
            engine = "llama.cpp" if self._find_llama_server() else ("ollama" if self._find_ollama() else "")
        if engine == "ollama":
            return self.start_ollama(model_id, getattr(model, "name", model_id), path)
        if engine in ("llama.cpp", "llama", ""):
            if not self._find_llama_server() and self._find_ollama():
                return self.start_ollama(model_id, getattr(model, "name", model_id), path)
            return self.start_llama(
                model_id,
                getattr(model, "name", model_id),
                path,
                context=context,
                gpu_layers=gpu_layers,
            )
        raise RuntimeErrorVortex(f"Неизвестный локальный backend: {engine}")

    def stop(self, model_id: str) -> bool:
        with self._lock:
            server = self._servers.pop(model_id, None)
            if server is None:
                return False
            process = server.process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=10)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except Exception:
                    pass
            self._log(model_id, "Сервер остановлен.\n")
        return True

    def stop_all(self) -> int:
        with self._lock:
            ids = list(self._servers)
        return sum(1 for model_id in ids if self.stop(model_id))

    def install_llama_cpp(self, timeout: float = 900.0, on_log: Any | None = None) -> dict[str, Any]:
        """Download a matching prebuilt llama.cpp release into the runtime directory."""

        def log(message: str) -> None:
            if on_log:
                try:
                    on_log(message)
                except Exception:
                    pass

        system = platform.system().lower()
        machine = platform.machine().lower()
        if system not in ("linux", "windows", "darwin"):
            raise RuntimeErrorVortex(f"Автоустановка llama.cpp не поддерживается на {system}.")
        log("Запрашиваю последний релиз llama.cpp на GitHub…")
        headers = {"User-Agent": "VortexCode-ModelCenter/1.0", "Accept": "application/vnd.github+json"}
        try:
            release = requests.get(
                "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest",
                headers=headers,
                timeout=30,
            )
            release.raise_for_status()
            data = release.json()
        except requests.RequestException as exc:
            raise RuntimeErrorVortex(f"Не удалось получить релиз llama.cpp: {exc}") from exc
        assets = data.get("assets") or []
        tag = str(data.get("tag_name") or "latest")
        wanted: list[str] = []
        if system == "linux":
            if "arm" in machine or "aarch64" in machine:
                wanted = ["bin-ubuntu-arm64", "bin-linux-arm64"]
            else:
                wanted = ["bin-ubuntu-x64", "bin-linux-x64"]
            if any("vulkan" in str(a.get("name", "")).lower() for a in assets):
                wanted = [w + "-vulkan" for w in wanted] + wanted
        elif system == "windows":
            wanted = ["bin-win-cpu-x64", "bin-win-x64"]
        else:
            wanted = ["bin-macos-arm64" if "arm" in machine else "bin-macos-x64"]
        selected = None
        for pattern in wanted:
            for asset in assets:
                name = str(asset.get("name") or "")
                if pattern and pattern in name and name.endswith(".zip"):
                    selected = asset
                    break
            if selected:
                break
        if selected is None:
            names = ", ".join(str(a.get("name")) for a in assets[:12])
            raise RuntimeErrorVortex(f"Не найден подходящий архив llama.cpp для {system}/{machine}. Доступны: {names}")
        url = str(selected.get("browser_download_url") or "")
        if not url.startswith("https://github.com/"):
            raise RuntimeErrorVortex("Неожиданный URL релиза llama.cpp; установка отменена.")
        target = paths.runtime_dir() / "llama.cpp"
        target.mkdir(parents=True, exist_ok=True)
        archive = target / str(selected.get("name"))
        log(f"Скачиваю {selected.get('name')} ({round(int(selected.get('size') or 0) / 1024**2, 1)} МБ)…")
        started = time.time()
        hasher = hashlib.sha256()
        try:
            with requests.get(url, stream=True, timeout=60, headers={"User-Agent": "VortexCode-ModelCenter/1.0"}) as response:
                response.raise_for_status()
                from urllib.parse import urlparse

                final_host = (urlparse(response.url).hostname or "").lower()
                if not (final_host == "github.com" or final_host.endswith(".githubusercontent.com")):
                    raise RuntimeErrorVortex(f"Релиз llama.cpp перенаправлен на недопустимый хост: {final_host}")
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                with open(archive, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            handle.write(chunk)
                            hasher.update(chunk)
                            done += len(chunk)
                            if total and done % (16 * 1024 * 1024) < 1024 * 1024:
                                speed = done / max(0.1, time.time() - started) / 1024**2
                                log(f"Загружено {done / 1024**2:.1f}/{total / 1024**2:.1f} МБ ({speed:.1f} МБ/с)")
        except requests.RequestException as exc:
            raise RuntimeErrorVortex(f"Ошибка скачивания llama.cpp: {exc}") from exc
        log("Распаковываю архив…")
        try:
            with zipfile.ZipFile(archive) as zf:
                base = target.resolve()
                for member in zf.infolist():
                    destination = (target / member.filename).resolve()
                    if base not in destination.parents and destination != base:
                        raise RuntimeErrorVortex("Архив содержит недопустимые пути; установка отменена.")
                    if member.is_dir():
                        destination.mkdir(parents=True, exist_ok=True)
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member) as source, open(destination, "wb") as out:
                        shutil.copyfileobj(source, out)
                    if member.filename.endswith(("llama-server", "llama-server.exe")) or "/bin/" in member.filename.replace("\\", "/"):
                        try:
                            destination.chmod(destination.stat().st_mode | 0o755)
                        except OSError:
                            pass
        except (OSError, zipfile.BadZipFile) as exc:
            raise RuntimeErrorVortex(f"Не удалось распаковать llama.cpp: {exc}") from exc
        server_path = ""
        for name in ("llama-server", "llama-server.exe"):
            found = list(target.rglob(name))
            if found:
                server_path = str(found[0])
                break
        if not server_path:
            raise RuntimeErrorVortex("В архиве не найден llama-server.")
        self._backend_cache = None
        try:
            archive.unlink()
        except OSError:
            pass
        log(f"llama.cpp готов: {server_path}")
        return {
            "ok": True,
            "tag": tag,
            "path": server_path,
            "asset": str(selected.get("name")),
            "sha256": hasher.hexdigest(),
            "installed_at": time.time(),
        }


def shlex_join(args: list[str]) -> str:
    return " ".join(subprocess.list2cmdline([a]) if sys.platform == "win32" else _quote(a) for a in args)


def _quote(value: str) -> str:
    if not value or re.search(r"[\s\"']", value):
        return "'" + value.replace("'", "'\\''") + "'"
    return value
