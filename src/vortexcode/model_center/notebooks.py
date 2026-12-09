"""User Jupyter Notebook manager with a real static security analyzer.

Notebooks are treated as untrusted data: the original file is copied, never
modified, dangerous operations are reported, and execution of untrusted code
requires an explicit one-time confirmation token.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import paths

SHELL_PATTERNS = [
    (re.compile(r"^\s*![^\n]+", re.MULTILINE), "shell", "high", "Shell-команда в ячейке (!)"),
    (re.compile(r"%%(?:bash|sh|script)\b"), "shell", "high", "Магия %%bash/%%sh"),
    (re.compile(r"%pip\b"), "package", "medium", "%pip устанавливает пакеты"),
    (re.compile(r"os\.system\s*\("), "shell", "high", "os.system"),
    (re.compile(r"os\.popen\s*\("), "shell", "high", "os.popen"),
    (re.compile(r"subprocess\.(?:run|Popen|call|check_output|check_call)\s*\("), "shell", "high", "subprocess"),
]
DANGER_PATTERNS = [
    (re.compile(r"shutil\.rmtree\s*\("), "destructive", "critical", "Удаление директорий (shutil.rmtree)"),
    (re.compile(r"os\.(?:remove|unlink|rmdir)\s*\("), "destructive", "high", "Удаление файлов"),
    (re.compile(r"Path\([^)]*\)\.unlink\s*\("), "destructive", "high", "Удаление файлов"),
    (re.compile(r"rm\s+-rf\b"), "destructive", "critical", "rm -rf"),
    (re.compile(r"chmod\s+777"), "permissions", "high", "Ослабление прав доступа"),
    (re.compile(r"\bchown\s+root"), "permissions", "high", "Смена владельца"),
    (re.compile(r"eval\s*\(|\bexec\s*\(|compile\s*\("), "code_exec", "high", "eval/exec/compile"),
    (re.compile(r"__import__\s*\("), "code_exec", "medium", "Динамический импорт"),
    (re.compile(r"pickle\.loads?\s*\("), "code_exec", "high", "Десериализация pickle"),
    (re.compile(r"mount\s+.*google\.drive|drive\.mount"), "filesystem", "medium", "Доступ к Google Drive"),
]
NETWORK_PATTERNS = [
    (re.compile(r"\brequests\.(?:get|post|put|delete|head|patch)\s*\("), "network", "medium", "HTTP-запросы requests"),
    (re.compile(r"urllib\.request|urlopen\s*\("), "network", "medium", "HTTP-запросы urllib"),
    (re.compile(r"httpx\.|aiohttp\."), "network", "medium", "HTTP-клиент"),
    (re.compile(r"socket\.socket\s*\("), "network", "high", "Сырые сокеты"),
    (re.compile(r"gradio\.|ngrok|cloudflared|localtunnel"), "network", "high", "Публикация сетевого сервиса"),
    (re.compile(r"wget\s+|curl\s+"), "network", "high", "Скачивание через wget/curl"),
]
SECRET_PATTERNS = [
    (re.compile(r"getpass\.(?:getpass|getuser)\s*\("), "secrets", "medium", "Запрос пароля"),
    (re.compile(r"\.env\b|dotenv"), "secrets", "low", "Чтение .env"),
    (re.compile(r"(?:API_KEY|TOKEN|SECRET|PASSWORD)\s*="), "secrets", "medium", "Секреты в коде"),
    (re.compile(r"google\.colab\.auth|drive\.mount"), "secrets", "low", "Доступ к аккаунту Google"),
]
MODEL_HINTS = [
    (re.compile(r"llama_cpp|llama-cpp-python|from llama_cpp"), "llama.cpp"),
    (re.compile(r"AutoModelForCausalLM|transformers"), "transformers"),
    (re.compile(r"vllm"), "vLLM"),
    (re.compile(r"ollama"), "Ollama"),
    (re.compile(r"torch\.cuda|cuda"), "CUDA"),
]
SERVER_HINTS = [
    re.compile(r"FastAPI\s*\(|Flask\s*\(|app\s*=\s*FastAPI"),
    re.compile(r"@app\.(?:get|post|route)\s*\("),
    re.compile(r"uvicorn\.run\s*\("),
    re.compile(r"gradio\.Interface|gr\.Interface"),
    re.compile(r"/v1/chat/completions"),
]
IMPORT_TO_PACKAGE = {
    "sklearn": "scikit-learn",
    "cv2": "opencv-python",
    "PIL": "Pillow",
    "yaml": "pyyaml",
    "google.colab": "google-colab",
    "llama_cpp": "llama-cpp-python",
    "bs4": "beautifulsoup4",
}


def _cell_source(cell: dict[str, Any]) -> str:
    source = cell.get("source", "")
    return "".join(source) if isinstance(source, list) else str(source)


def _load_notebook(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Не удалось прочитать .ipynb: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("cells"), list):
        raise ValueError("Файл не является корректным Jupyter Notebook.")
    return data


def _strip_magics(code: str) -> str:
    lines = []
    for line in code.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("!", "%", "?")):
            continue
        lines.append(line)
    return "\n".join(lines)


class NotebookSecurityAnalyzer:
    """Static analysis of notebook cells and imports."""

    def analyze(self, notebook: dict[str, Any], trusted: bool = False) -> dict[str, Any]:
        code_cells = [cell for cell in notebook.get("cells", []) if cell.get("cell_type") == "code"]
        combined = "\n\n".join(_cell_source(cell) for cell in code_cells)
        findings: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for pattern, category, severity, label in (*SHELL_PATTERNS, *DANGER_PATTERNS, *NETWORK_PATTERNS, *SECRET_PATTERNS):
            for match in pattern.finditer(combined):
                key = (category, label)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(
                    {
                        "category": category,
                        "severity": severity,
                        "title": label,
                        "excerpt": combined[max(0, match.start() - 40) : match.end() + 40].replace("\n", " ")[:180],
                    }
                )
        imports = self._imports(code_cells)
        packages = sorted({IMPORT_TO_PACKAGE.get(name, name.split(".")[0]) for name in imports})
        model_hints = sorted({label for pattern, label in MODEL_HINTS if pattern.search(combined)})
        server_hints = [pattern.pattern for pattern in SERVER_HINTS if pattern.search(combined)]
        has_server = bool(server_hints)
        endpoint_hint = ""
        port_match = re.search(r"port\s*=\s*(\d{2,5})", combined)
        if port_match:
            endpoint_hint = f"http://127.0.0.1:{port_match.group(1)}"
        elif "/v1/chat/completions" in combined:
            endpoint_hint = "http://127.0.0.1:<port>/v1"
        requires_gpu = bool(re.search(r"torch\.cuda|cuda|gpu|nvidia", combined, re.IGNORECASE))
        requires_memory_gb = None
        mem = re.search(r"(\d+(?:\.\d+)?)\s*GB", combined, re.IGNORECASE)
        if mem:
            try:
                requires_memory_gb = float(mem.group(1))
            except ValueError:
                requires_memory_gb = None
        high_risk = any(f["severity"] in {"high", "critical"} for f in findings)
        return {
            "trusted": trusted,
            "requires_confirmation": (not trusted) and (high_risk or has_server or bool(imports)),
            "risk_level": "critical" if any(f["severity"] == "critical" for f in findings) else ("high" if high_risk else ("medium" if findings else "low")),
            "findings": findings,
            "imports": sorted(imports),
            "packages": packages,
            "model_hints": model_hints,
            "has_server": has_server,
            "endpoint_hint": endpoint_hint,
            "requires_gpu": requires_gpu,
            "requires_memory_gb": requires_memory_gb,
            "code_cells": len(code_cells),
            "analyzed_at": time.time(),
            "summary": self._summary(findings, imports, has_server),
        }

    @staticmethod
    def _summary(findings: list[dict[str, Any]], imports: set[str], has_server: bool) -> str:
        parts = []
        if findings:
            parts.append(f"Найдено потенциально опасных операций: {len(findings)}.")
        else:
            parts.append("Опасных операций не найдено.")
        if imports:
            parts.append(f"Импортов: {len(imports)}.")
        parts.append("Блокнот публикует сетевой сервис." if has_server else "Сетевой сервер не обнаружен.")
        return " ".join(parts)

    @staticmethod
    def _imports(code_cells: list[dict[str, Any]]) -> set[str]:
        imports: set[str] = set()
        for cell in code_cells:
            code = _strip_magics(_cell_source(cell))
            try:
                tree = ast.parse(code or "")
            except SyntaxError:
                for match in re.finditer(r"^\s*(?:from|import)\s+([A-Za-z_][\w.]*)", code, re.MULTILINE):
                    imports.add(match.group(1))
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imports.add(alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.add(node.module)
        return imports


@dataclass
class NotebookRecord:
    id: str
    name: str
    original_path: str
    work_path: str
    result_path: str = ""
    trusted: bool = False
    status: str = "imported"
    run_mode: str = "local"
    settings: dict[str, Any] = field(default_factory=dict)
    security: dict[str, Any] = field(default_factory=dict)
    connection: dict[str, Any] = field(default_factory=dict)
    confirmation_token: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_run: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def public_dict(self) -> dict[str, Any]:
        data = self.to_dict()
        data.pop("confirmation_token", None)
        settings = dict(data.get("settings") or {})
        if settings.get("api_key"):
            settings["api_key"] = "***"
        data["settings"] = settings
        return data


class NotebookManager:
    """Import, analyze, execute and track user notebooks."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or paths.notebooks_dir()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.base_dir / "notebooks.json"
        self.analyzer = NotebookSecurityAnalyzer()
        self._lock = threading.RLock()
        self._records: dict[str, NotebookRecord] = {}
        self._processes: dict[str, subprocess.Popen[Any]] = {}
        self._logs: dict[str, list[str]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for item in raw.get("notebooks", []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            try:
                record = NotebookRecord(**{k: v for k, v in item.items() if k in NotebookRecord.__dataclass_fields__})
            except TypeError:
                continue
            if record.status == "running" and record.id not in self._processes:
                record.status = "stopped"
            self._records[record.id] = record

    def _save(self) -> None:
        try:
            payload = {"updated_at": time.time(), "notebooks": [record.to_dict() for record in self._records.values()]}
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [record.public_dict() for record in sorted(self._records.values(), key=lambda r: r.created_at, reverse=True)]

    def get(self, notebook_id: str) -> NotebookRecord | None:
        with self._lock:
            return self._records.get(notebook_id)

    def import_notebook(self, source: Path, name: str | None = None, run_mode: str = "local") -> NotebookRecord:
        source = Path(source).expanduser().resolve()
        if not source.is_file():
            raise ValueError(f"Файл не найден: {source}")
        if source.suffix.lower() != ".ipynb":
            raise ValueError("Поддерживаются только файлы .ipynb.")
        notebook = _load_notebook(source)
        metadata = notebook.get("metadata") or {}
        trusted = bool((metadata.get("vortex") or {}).get("generated")) or "vortex-sandbox" in str(source)
        nb_id = f"nb-{uuid.uuid4().hex[:10]}"
        target_dir = self.base_dir / nb_id
        target_dir.mkdir(parents=True, exist_ok=True)
        original_copy = target_dir / "original.ipynb"
        work_copy = target_dir / "work.ipynb"
        shutil.copy2(source, original_copy)
        shutil.copy2(source, work_copy)
        security = self.analyzer.analyze(notebook, trusted=trusted)
        record = NotebookRecord(
            id=nb_id,
            name=(name or source.stem)[:120],
            original_path=str(original_copy),
            work_path=str(work_copy),
            trusted=trusted,
            status="analyzed",
            run_mode="local" if run_mode not in ("local", "colab") else run_mode,
            settings={"timeout_seconds": 900, "source_path": str(source)},
            security=security,
            confirmation_token=uuid.uuid4().hex,
            connection={
                "model_hints": security.get("model_hints", []),
                "has_server": security.get("has_server", False),
                "endpoint_hint": security.get("endpoint_hint", ""),
                "connected": False,
            },
        )
        self._records[nb_id] = record
        self._save()
        return record

    def update_settings(self, notebook_id: str, settings: dict[str, Any]) -> NotebookRecord:
        record = self.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        allowed = {"timeout_seconds", "keep_output", "endpoint", "model_name", "api_key", "auto_connect"}
        with self._lock:
            for key, value in (settings or {}).items():
                if key in allowed:
                    record.settings[key] = value
            if "run_mode" in settings:
                mode = str(settings["run_mode"]).lower()
                if mode in ("local", "colab"):
                    record.run_mode = mode
            record.updated_at = time.time()
            self._save()
        return record

    def rename(self, notebook_id: str, name: str) -> NotebookRecord:
        record = self.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        clean = (name or "").strip()
        if not clean:
            raise ValueError("Имя не может быть пустым.")
        with self._lock:
            record.name = clean[:120]
            record.updated_at = time.time()
            self._save()
        return record

    def duplicate(self, notebook_id: str) -> NotebookRecord:
        record = self.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        return self.import_notebook(Path(record.work_path), name=f"{record.name} copy", run_mode=record.run_mode)

    def remove(self, notebook_id: str, delete_work: bool = True) -> bool:
        record = self.get(notebook_id)
        if record is None:
            return False
        self.stop(notebook_id)
        with self._lock:
            self._records.pop(notebook_id, None)
            self._processes.pop(notebook_id, None)
            self._logs.pop(notebook_id, None)
            self._save()
        if delete_work:
            target = Path(record.work_path).parent.resolve()
            if paths.is_inside(target, self.base_dir):
                shutil.rmtree(target, ignore_errors=True)
        return True

    def analyze(self, notebook_id: str) -> dict[str, Any]:
        record = self.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        notebook = _load_notebook(Path(record.work_path))
        security = self.analyzer.analyze(notebook, trusted=record.trusted)
        with self._lock:
            record.security = security
            record.connection.update(
                {
                    "model_hints": security.get("model_hints", []),
                    "has_server": security.get("has_server", False),
                    "endpoint_hint": security.get("endpoint_hint", ""),
                }
            )
            record.updated_at = time.time()
            self._save()
        return security

    def _check_confirmation(self, record: NotebookRecord, confirmation: str | None) -> None:
        if record.trusted:
            return
        if not record.security.get("requires_confirmation") and record.security.get("risk_level") == "low":
            return
        if not confirmation or not hmac_compare(confirmation, record.confirmation_token):
            raise PermissionError(
                "Блокнот недоверенный. Ознакомьтесь с отчётом безопасности и подтвердите запуск "
                "(one-time token)."
            )

    def _sanitized_env(self) -> dict[str, str]:
        env = dict(os.environ)
        for name in list(env):
            upper = name.upper()
            if any(marker in upper for marker in ("API_KEY", "TOKEN", "SECRET", "PASSWORD")):
                env.pop(name, None)
        env["PYTHONIOENCODING"] = "utf-8"
        env["JUPYTER_PLATFORM_DIRS"] = "1"
        return env

    def launch(
        self,
        notebook_id: str,
        confirmation: str | None = None,
        colab_manager: Any | None = None,
        colab_session: str | None = None,
    ) -> dict[str, Any]:
        record = self.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        if record.status == "running":
            raise RuntimeError("Блокнот уже запущен.")
        self._check_confirmation(record, confirmation)
        if record.run_mode == "colab":
            return self._launch_colab(record, colab_manager, colab_session)
        return self._launch_local(record)

    def _launch_local(self, record: NotebookRecord) -> dict[str, Any]:
        jupyter = shutil.which("jupyter")
        module_available = subprocess.run(
            [sys.executable, "-c", "import nbconvert, nbclient"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).returncode == 0
        work_path = Path(record.work_path)
        result_path = work_path.with_name("result.ipynb")
        log_path = Path(record.work_path).parent / "run.log"
        timeout = int(record.settings.get("timeout_seconds") or 900)
        if not jupyter and not module_available:
            install_cmd = [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-q",
                "nbconvert",
                "nbclient",
                "ipykernel",
            ]
            try:
                with open(log_path, "w", encoding="utf-8") as install_log:
                    install_log.write("$ " + " ".join(install_cmd) + "\n")
                    install_log.flush()
                    install = subprocess.run(
                        install_cmd,
                        stdout=install_log,
                        stderr=subprocess.STDOUT,
                        timeout=900,
                        check=False,
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(f"Не удалось установить nbconvert/nbclient: {exc}") from exc
            if install.returncode != 0:
                raise RuntimeError(
                    "Не удалось автоматически установить nbconvert/nbclient. "
                    f"Смотрите лог: {log_path}"
                )
            jupyter = shutil.which("jupyter")
            module_available = True
        if jupyter:
            command = [
                jupyter,
                "nbconvert",
                "--to",
                "notebook",
                "--execute",
                "--output",
                result_path.name,
                str(work_path),
            ]
        else:
            command = [
                sys.executable,
                "-m",
                "jupyter",
                "nbconvert",
                "--to",
                "notebook",
                "--execute",
                "--output",
                result_path.name,
                str(work_path),
            ]
        start = time.time()
        with open(log_path, "w", encoding="utf-8") as log_handle:
            process = subprocess.Popen(
                command,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                text=True,
                cwd=str(work_path.parent),
                env=self._sanitized_env(),
                start_new_session=True,
            )
        with self._lock:
            self._processes[record.id] = process
            record.status = "running"
            record.error = ""
            record.last_run = {
                "mode": "local",
                "started_at": start,
                "pid": process.pid,
                "log_path": str(log_path),
                "result_path": str(result_path),
                "timeout_seconds": timeout,
            }
            self._save()
            self._logs[record.id] = [f"$ {' '.join(command)}"]

        def monitor() -> None:
            try:
                process.wait(timeout=timeout)
                status = "completed" if process.returncode == 0 else "error"
            except subprocess.TimeoutExpired:
                self.stop(record.id)
                status = "timeout"
            with self._lock:
                record.status = status
                record.updated_at = time.time()
                if result_path.exists():
                    record.result_path = str(result_path)
                    self._inspect_outputs(record, result_path)
                if status != "completed":
                    record.error = f"Процесс завершился со статусом {status}."
                self._processes.pop(record.id, None)
                self._save()

        threading.Thread(target=monitor, name=f"vortex-notebook-{record.id}", daemon=True).start()
        return {"ok": True, "notebook": record.public_dict(), "log_path": str(log_path)}

    def _launch_colab(self, record: NotebookRecord, colab_manager: Any, colab_session: str | None) -> dict[str, Any]:
        if colab_manager is None:
            from .colab import ColabManager

            colab_manager = ColabManager()
        session = colab_session
        if not session:
            created = colab_manager.create_session(f"nb-{record.id}")
            session = created["session"]["name"]
        remote = f"/content/{Path(record.work_path).name}"
        try:
            upload = colab_manager.upload(session, Path(record.work_path), remote)
            if not upload.get("ok"):
                pass
        except Exception:
            pass
        result = colab_manager.exec_python(session, file=Path(record.work_path), timeout=int(record.settings.get("timeout_seconds") or 1800))
        with self._lock:
            record.status = "completed" if result.get("ok") else "error"
            record.last_run = {
                "mode": "colab",
                "session": session,
                "started_at": time.time(),
                "output": (result.get("output") or "")[-4000:],
            }
            if not result.get("ok"):
                record.error = (result.get("output") or "")[-1000:]
            record.updated_at = time.time()
            self._save()
        return {"ok": bool(result.get("ok")), "notebook": record.public_dict(), "session": session, "output": result.get("output")}

    def _inspect_outputs(self, record: NotebookRecord, result_path: Path) -> None:
        try:
            notebook = _load_notebook(result_path)
        except ValueError:
            return
        text_parts: list[str] = []
        for cell in notebook.get("cells", []):
            for output in cell.get("outputs", []) or []:
                for item in output.get("text", []) or []:
                    text_parts.append(str(item))
                data = output.get("data") or {}
                for value in data.values():
                    if isinstance(value, list):
                        text_parts.extend(str(v) for v in value)
        text = "\n".join(text_parts)
        endpoint_match = re.search(r"https?://(?:127\.0\.0\.1|localhost):\d{2,5}(?:/\S*)?", text)
        if endpoint_match:
            record.connection.update(
                {
                    "has_server": True,
                    "endpoint_hint": endpoint_match.group(0).rstrip("/"),
                    "detected_at": time.time(),
                }
            )
            record.status = "completed"

    def stop(self, notebook_id: str) -> bool:
        record = self.get(notebook_id)
        if record is None:
            return False
        with self._lock:
            process = self._processes.pop(notebook_id, None)
            record.status = "stopped"
            record.updated_at = time.time()
            self._save()
        if process is not None and process.poll() is None:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except (OSError, AttributeError):
                try:
                    process.terminate()
                except OSError:
                    pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except (OSError, AttributeError):
                    try:
                        process.kill()
                    except OSError:
                        pass
        return True

    def logs(self, notebook_id: str, tail: int = 200) -> list[str]:
        record = self.get(notebook_id)
        if record is None:
            return []
        log_path = Path(record.last_run.get("log_path") or Path(record.work_path).parent / "run.log")
        if log_path.exists():
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                return lines[-tail:]
            except OSError:
                pass
        return list(self._logs.get(notebook_id, []))[-tail:]

    def results(self, notebook_id: str) -> dict[str, Any]:
        record = self.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        result_path = Path(record.result_path) if record.result_path else Path(record.work_path).with_name("result.ipynb")
        if not result_path.exists():
            return {"available": False, "path": str(result_path)}
        try:
            notebook = _load_notebook(result_path)
        except ValueError as exc:
            return {"available": False, "error": str(exc), "path": str(result_path)}
        outputs = []
        for cell in notebook.get("cells", []):
            for output in cell.get("outputs", []) or []:
                text = output.get("text")
                if isinstance(text, list):
                    text = "".join(str(item) for item in text)
                if text:
                    outputs.append(str(text)[:4000])
        return {"available": True, "path": str(result_path), "outputs": outputs[-40:]}


def hmac_compare(left: str, right: str) -> bool:
    import hmac

    return hmac.compare_digest(str(left), str(right))
