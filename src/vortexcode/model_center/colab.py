"""Google Colab integration: CLI discovery, OAuth flow, sessions and Autopilot.

The manager drives the official ``google-colab-cli`` (``colab``). Every command
and flag is probed through ``colab --help`` before use; unsupported features
produce an explicit error instead of an invented command. User text is never
interpolated into executable Python: chat payloads travel as JSON files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from . import paths

URL_RE = re.compile(r"https://[^\s<>'\"]+")
STAGE_RE = re.compile(r"\[VORTEX_STAGE\]\s*([a-z_]+)(?:\s+(.*))?")


class ColabError(RuntimeError):
    pass


class ColabNotInstalled(ColabError):
    pass


class ColabNotAuthenticated(ColabError):
    pass


class ColabUnsupported(ColabError):
    pass


@dataclass
class ColabSessionRecord:
    name: str
    model_id: str = ""
    model_name: str = ""
    device: str = ""
    accelerator: str = ""
    status: str = "unknown"
    created_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    hardware: dict[str, Any] = field(default_factory=dict)
    notebook_path: str = ""
    log_path: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ColabCLI:
    """Locate and probe the official Colab CLI."""

    def __init__(self, binary: str | None = None) -> None:
        self._binary = (binary or "").strip()
        self._help_cache: dict[str, str] = {}
        self._commands: set[str] | None = None
        self._version_cache: str | None = None

    def candidates(self) -> list[str]:
        result: list[str] = []
        env_bin = os.environ.get("VORTEX_COLAB_BIN", "").strip()
        if env_bin:
            result.append(env_bin)
        found = shutil.which("colab")
        if found:
            result.append(found)
        home = Path.home()
        result.extend(
            [
                str(home / ".local" / "bin" / "colab"),
                str(home / ".local" / "share" / "uv" / "tools" / "google-colab-cli" / "bin" / "colab"),
                str(home / ".vortexcode" / "colab-cli" / "bin" / "colab"),
                str(home / ".vortexcode" / "colab-cli" / "Scripts" / "colab.exe"),
                str(paths.runtime_dir() / "colab-cli" / "bin" / "colab"),
            ]
        )
        return result

    @property
    def binary(self) -> str:
        if self._binary and Path(self._binary).exists():
            return self._binary
        for candidate in self.candidates():
            if candidate and Path(candidate).exists() and os.access(candidate, os.X_OK):
                self._binary = candidate
                return candidate
        return ""

    @property
    def installed(self) -> bool:
        return bool(self.binary)

    def help(self, command: str | None = None, timeout: float = 20.0) -> str:
        cache_key = command or "__root__"
        if cache_key in self._help_cache:
            return self._help_cache[cache_key]
        binary = self.binary
        if not binary:
            raise ColabNotInstalled("Google Colab CLI не установлен.")
        args = [binary, "--help"] if not command else [binary, command, "--help"]
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ColabError(f"Не удалось запустить colab --help: {exc}") from exc
        text = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
        self._help_cache[cache_key] = text
        return text

    def commands(self) -> set[str]:
        if self._commands is not None:
            return self._commands
        text = ""
        try:
            text = self.help()
        except ColabError:
            return set()
        known = {
            "new",
            "sessions",
            "status",
            "exec",
            "install",
            "upload",
            "download",
            "log",
            "usage",
            "restart-kernel",
            "stop",
            "logout",
            "login",
            "auth",
            "list",
            "kill",
        }
        found = set()
        lower = text.lower()
        for command in known:
            if re.search(rf"(^|\s|\[|\|){re.escape(command)}(\s|$|\]|\||,)", lower):
                found.add(command)
        return found

    def supports(self, command: str) -> bool:
        return command in self.commands()

    def supports_option(self, command: str, *names: str) -> str:
        try:
            text = self.help(command)
        except ColabError:
            return ""
        for name in names:
            pattern = rf"(?:^|[\s,]){re.escape(name)}(?:[\s,=]|$)"
            if re.search(pattern, text, flags=re.MULTILINE):
                return name
        return ""

    def version(self) -> str:
        if not self.installed:
            return ""
        if self._version_cache is not None:
            return self._version_cache
        for args in ([self.binary, "--version"], [self.binary, "version"]):
            try:
                result = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
            except (OSError, subprocess.SubprocessError):
                continue
            text = (result.stdout or result.stderr or "").strip()
            if result.returncode == 0 and text:
                self._version_cache = text.splitlines()[0][:160]
                return self._version_cache
        self._version_cache = ""
        return ""

    def run(
        self,
        args: list[str],
        timeout: float = 120.0,
        input_text: str | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        if not self.binary:
            raise ColabNotInstalled("Google Colab CLI не установлен.")
        command = [self.binary, *args]
        try:
            if on_line is None:
                try:
                    result = subprocess.run(
                        command,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        check=False,
                        input=input_text,
                        stdin=subprocess.DEVNULL if input_text is None else None,
                        env=self._env(),
                    )
                except subprocess.TimeoutExpired as exc:
                    raise ColabError(
                        f"Команда `colab {args[0] if args else ''}` не завершилась за {int(timeout)} с. "
                        "Проверьте авторизацию/сеть или повторите."
                    ) from exc
                output = (result.stdout or "") + (result.stderr or "")
                return {
                    "ok": result.returncode == 0,
                    "returncode": result.returncode,
                    "output": output,
                    "command": " ".join(command[:2]),
                }
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                text=True,
                bufsize=1,
                env=self._env(),
            )
            lines: list[str] = []
            assert process.stdout is not None

            def pump() -> None:
                try:
                    for line in iter(process.stdout.readline, ""):
                        lines.append(line)
                        on_line(line.rstrip("\n"))
                except (OSError, ValueError):
                    pass

            reader = threading.Thread(target=pump, daemon=True)
            reader.start()
            try:
                if input_text is not None and process.stdin is not None:
                    process.stdin.write(input_text)
                    process.stdin.flush()
                    process.stdin.close()
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise ColabError(f"Команда colab не завершилась за {int(timeout)} с.")
            reader.join(timeout=5)
            return {
                "ok": process.returncode == 0,
                "returncode": process.returncode,
                "output": "".join(lines),
                "command": " ".join(command[:2]),
            }
        except FileNotFoundError as exc:
            raise ColabNotInstalled("Google Colab CLI не найден.") from exc

    @staticmethod
    def _env() -> dict[str, str]:
        env = dict(os.environ)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env["BROWSER"] = env.get("BROWSER", "true" if env.get("VORTEX_COLAB_NO_BROWSER") == "1" else "xdg-open")
        return env

    def install(self, on_log: Callable[[str], None] | None = None) -> dict[str, Any]:
        def log(message: str) -> None:
            if on_log:
                try:
                    on_log(message)
                except Exception:
                    pass

        if self.installed:
            return {"ok": True, "binary": self.binary, "already_installed": True, "version": self.version()}
        uv = shutil.which("uv")
        if uv:
            log("Устанавливаю google-colab-cli через uv tool install…")
            try:
                result = subprocess.run(
                    [uv, "tool", "install", "google-colab-cli"],
                    capture_output=True,
                    text=True,
                    timeout=900,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise ColabError(f"uv tool install завершился ошибкой: {exc}") from exc
            log((result.stdout or "") + (result.stderr or ""))
            self._binary = ""
            self._help_cache.clear()
            self._commands = None
            self._version_cache = None
            if self.installed:
                return {"ok": True, "binary": self.binary, "version": self.version()}
        log("Создаю изолированное окружение и устанавливаю google-colab-cli через pip…")
        target = paths.runtime_dir() / "colab-cli"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            create = subprocess.run([sys.executable, "-m", "venv", str(target)], capture_output=True, text=True, timeout=300, check=False)
            if create.returncode != 0:
                raise ColabError(f"Не удалось создать venv для Colab CLI: {(create.stderr or '')[:400]}")
        pip_python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not pip_python.exists():
            raise ColabError("Не найден Python внутри окружения Colab CLI.")
        result = subprocess.run(
            [str(pip_python), "-m", "pip", "install", "--disable-pip-version-check", "google-colab-cli"],
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        log((result.stdout or "") + (result.stderr or ""))
        self._binary = ""
        self._help_cache.clear()
        self._commands = None
        self._version_cache = None
        if not self.installed:
            raise ColabError(
                "google-colab-cli установлен, но исполняемый файл colab не найден. "
                "Проверьте лог установки и PATH."
            )
        return {"ok": True, "binary": self.binary, "version": self.version()}


class ColabAuthProcess:
    """Interactive OAuth process driven by the official CLI."""

    def __init__(self, cli: ColabCLI) -> None:
        self.cli = cli
        self.process: subprocess.Popen[str] | None = None
        self.output: list[str] = []
        self.url: str = ""
        self.status: str = "starting"
        self.error: str = ""
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not self.cli.installed:
            raise ColabNotInstalled("Google Colab CLI не установлен.")
        command: list[str] = []
        if self.cli.supports("login"):
            command = [self.cli.binary, "login"]
        elif self.cli.supports("auth"):
            command = [self.cli.binary, "auth", "login"]
        elif self.cli.supports("sessions"):
            command = [self.cli.binary, "sessions"]
        elif self.cli.supports("new"):
            command = [self.cli.binary, "new"]
        else:
            raise ColabUnsupported(
                "Установленная версия Colab CLI не предоставляет команду авторизации. "
                "Обновите google-colab-cli."
            )
        env = ColabCLI._env()
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            for line in iter(self.process.stdout.readline, ""):
                with self._lock:
                    self.output.append(line.rstrip("\n"))
                    if len(self.output) > 400:
                        self.output = self.output[-400:]
                match = URL_RE.search(line)
                if match and not self.url:
                    self.url = match.group(0).rstrip(").,;")
                    if os.environ.get("VORTEX_COLAB_NO_BROWSER") != "1":
                        try:
                            webbrowser.open(self.url)
                        except Exception:
                            pass
        except (OSError, ValueError):
            pass
        finally:
            code = self.process.wait()
            with self._lock:
                if self.status == "starting":
                    self.status = "authenticated" if code == 0 else "failed"
                    if code != 0 and not self.error:
                        self.error = f"CLI завершился с кодом {code}."

    def submit_code(self, code: str) -> None:
        if self.process is None or self.process.stdin is None:
            raise ColabError("Процесс авторизации не запущен.")
        self.process.stdin.write((code or "").strip() + "\n")
        self.process.stdin.flush()

    def wait(self, timeout: float = 300.0) -> dict[str, Any]:
        if self.process is None:
            return {"ok": False, "status": self.status, "error": "Процесс не запущен."}
        try:
            code = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with self._lock:
                self.status = "timeout"
                self.error = f"Авторизация не завершилась за {int(timeout)} с."
            return self.snapshot()
        with self._lock:
            self.status = "authenticated" if code == 0 else "failed"
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self.status,
                "url": self.url,
                "output": "\n".join(self.output[-80:]),
                "error": self.error,
                "running": bool(self.process and self.process.poll() is None),
            }

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=5)
            except Exception:
                try:
                    self.process.kill()
                except Exception:
                    pass
        with self._lock:
            self.status = "cancelled"


def generate_notebook(model: Any, variant: Any, settings: Any = None) -> dict[str, Any]:
    """Create a ten-cell Jupyter Notebook for automated Colab inference."""

    model_id = getattr(model, "id", "model")
    model_name = getattr(model, "name", model_id)
    repo = getattr(model, "repo", "")
    filename = getattr(variant, "filename", "")
    quant = getattr(variant, "quant", "")
    size_bytes = int(getattr(variant, "size_bytes", 0) or 0)
    context = int(getattr(model, "context_window", 8192))
    layers = int(getattr(model, "layers", 32))
    kv_heads = int(getattr(model, "kv_heads", 8))
    head_dim = int(getattr(model, "head_dim", 128))
    gen = getattr(settings, "generation", None)
    num_ctx = int(min(context, getattr(gen, "num_ctx", 8192) if gen else 8192))
    max_tokens = int(getattr(gen, "max_tokens", 2048) if gen else 2048)
    temperature = float(getattr(gen, "temperature", 0.2) if gen else 0.2)

    def code_cell(source: str) -> dict[str, Any]:
        return {
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": source.strip("\n").splitlines(keepends=True),
        }

    env_cell = '''
import json, os, platform, shutil, subprocess, sys, time
STATE = {"model_id": %r, "model_name": %r, "repo": %r, "filename": %r, "quant": %r, "size_bytes": %d,
         "layers": %d, "kv_heads": %d, "head_dim": %d, "context": %d, "requested_context": %d}
info = {
    "python": sys.version.split()[0],
    "platform": platform.platform(),
    "cpu_count": os.cpu_count(),
    "disk_free_gb": round(shutil.disk_usage("/content").free / 1024**3, 2) if os.path.isdir("/content") else None,
}
try:
    import psutil
    vm = psutil.virtual_memory()
    info["ram_total_gb"] = round(vm.total / 1024**3, 2)
    info["ram_available_gb"] = round(vm.available / 1024**3, 2)
except Exception:
    info["ram_total_gb"] = None
try:
    out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20)
    info["gpu"] = [line.strip() for line in out.stdout.splitlines() if line.strip()]
except Exception:
    info["gpu"] = []
try:
    import torch
    info["torch"] = torch.__version__
    info["cuda"] = bool(torch.cuda.is_available())
    if torch.cuda.is_available():
        info["cuda_device"] = torch.cuda.get_device_name(0)
        info["vram_total_gb"] = round(torch.cuda.get_device_properties(0).total_memory / 1024**3, 2)
except Exception:
    info["torch"] = None
    info["cuda"] = False
with open("/content/vortex_env.json", "w") as handle:
    json.dump(info, handle, indent=2)
print("[VORTEX_STAGE] hardware", json.dumps(info))
''' % (model_id, model_name, repo, filename, quant, size_bytes, layers, kv_heads, head_dim, context, num_ctx)

    deps_cell = '''
import glob, os, subprocess, sys, time

def run_pip(*args):
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *args]
    print("[VORTEX] $", " ".join(cmd), flush=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    if proc.stdout is not None:
        for line in iter(proc.stdout.readline, ""):
            if line.strip():
                print(line.rstrip(), flush=True)
    return proc.wait()

def cuda_wheel_index():
    version = None
    try:
        import torch
        version = getattr(torch.version, "cuda", None)
    except Exception:
        version = None
    if not version:
        for candidate in glob.glob("/usr/local/cuda*/lib64/libcudart.so.*"):
            name = os.path.basename(candidate)
            if "libcudart.so." in name:
                version = name.split("libcudart.so.", 1)[1]
                break
    if not version:
        return None
    try:
        major, minor = (int(x) for x in str(version).split(".")[:2])
    except Exception:
        return None
    if major >= 13:
        return "cu130"
    if major == 12:
        if minor >= 5:
            return "cu125"
        if minor >= 4:
            return "cu124"
        return "cu121"
    return None

run_pip("--upgrade", "huggingface_hub")
try:
    import llama_cpp
    print("[VORTEX] llama-cpp-python уже установлен:", getattr(llama_cpp, "__version__", "unknown"), flush=True)
except Exception:
    print("[VORTEX_STAGE] dependencies_install", flush=True)
    wheel_index = cuda_wheel_index()
    print("[VORTEX] CUDA wheel index:", wheel_index, flush=True)
    installed = False
    if wheel_index:
        code = run_pip(
            "llama-cpp-python",
            "--only-binary=:all:",
            "--force-reinstall",
            "--index-url", f"https://abetlen.github.io/llama-cpp-python/whl/{wheel_index}",
            "--extra-index-url", "https://pypi.org/simple",
        )
        if code == 0:
            try:
                import llama_cpp
                installed = True
            except Exception as exc:
                print("[VORTEX] Колесо установлено, но импорт не удался:", repr(exc), flush=True)
    if not installed:
        print("[VORTEX] Готовая CUDA-сборка недоступна — собираю llama-cpp-python (10–20 минут)…", flush=True)
        os.environ.setdefault("CMAKE_ARGS", "-DGGML_CUDA=on")
        os.environ.setdefault("FORCE_CMAKE", "1")
        code = run_pip("llama-cpp-python", "--no-cache-dir", "--force-reinstall")
        if code != 0:
            raise RuntimeError("llama-cpp-python installation failed")
        import llama_cpp
print("[VORTEX_STAGE] dependencies", getattr(llama_cpp, "__version__", "ok"), flush=True)
'''

    prep_cell = '''
import json, os
os.makedirs("/content/vortex", exist_ok=True)
os.makedirs("/content/vortex/models", exist_ok=True)
STATE["model_dir"] = "/content/vortex/models"
with open("/content/vortex/state.json", "w") as handle:
    json.dump(STATE, handle, indent=2)
print("[VORTEX_STAGE] prepared", STATE["model_dir"])
'''

    download_cell = '''
import json, os, time
from huggingface_hub import hf_hub_download
STATE = json.load(open("/content/vortex/state.json"))
repo_id = STATE["repo"]
filename = STATE["filename"]
target_dir = STATE["model_dir"]
started = time.time()
path = hf_hub_download(repo_id=repo_id, filename=filename, local_dir=target_dir, resume_download=True)
size = os.path.getsize(path)
STATE["model_path"] = path
STATE["downloaded_bytes"] = size
STATE["download_seconds"] = round(time.time() - started, 1)
json.dump(STATE, open("/content/vortex/state.json", "w"), indent=2)
if STATE.get("size_bytes") and size != STATE["size_bytes"]:
    raise RuntimeError(f"Размер файла не совпал: {size} != {STATE['size_bytes']}")
with open(path, "rb") as handle:
    if handle.read(4) != b"GGUF":
        raise RuntimeError("Файл не является GGUF")
print("[VORTEX_STAGE] download", json.dumps({"path": path, "size": size}))
'''

    optimize_cell = '''
import json
STATE = json.load(open("/content/vortex/state.json"))
env = json.load(open("/content/vortex_env.json"))
vram = float(env.get("vram_total_gb") or 0.0)
ram = float(env.get("ram_available_gb") or env.get("ram_total_gb") or 0.0)
weights_gb = STATE["downloaded_bytes"] / 1024**3
layers = int(STATE.get("layers") or 32)
kv_heads = int(STATE.get("kv_heads") or 8)
head_dim = int(STATE.get("head_dim") or 128)
kv_per_token_gb = (2 * layers * kv_heads * head_dim * 2) / 1024**3
context_limit = max(2048, min(int(STATE.get("context") or 8192), int(STATE.get("requested_context") or STATE.get("context") or 8192)))

def context_for(available_gb):
    if available_gb <= 0 or kv_per_token_gb <= 0:
        return 2048
    tokens = int(available_gb / kv_per_token_gb)
    tokens = (tokens // 512) * 512
    return max(2048, min(context_limit, tokens))

if env.get("cuda") and vram > 0:
    usable_vram = vram * 0.90
    if weights_gb + 1.5 <= usable_vram:
        gpu_layers = -1
    else:
        fraction = min(1.0, max(0.0, (usable_vram - 1.5) / max(0.1, weights_gb)))
        gpu_layers = int(layers * fraction)
    n_ctx = context_for(usable_vram - weights_gb - 1.5)
else:
    gpu_layers = 0
    n_ctx = context_for(ram * 0.85 - weights_gb - 0.8)
n_ctx = max(2048, min(context_limit, n_ctx))
STATE.update({"gpu_layers": gpu_layers, "n_ctx": n_ctx})
json.dump(STATE, open("/content/vortex/state.json", "w"), indent=2)
print("[VORTEX_STAGE] optimized", json.dumps({"gpu_layers": gpu_layers, "n_ctx": n_ctx, "context_limit": context_limit, "kv_per_token_kb": round(kv_per_token_gb * 1024**2, 1), "vram_gb": vram, "ram_gb": ram}))
'''

    load_cell = '''
import json, os, time
STATE = json.load(open("/content/vortex/state.json"))
KERNEL = r"""
import json, os, threading, time
from llama_cpp import Llama
STATE = json.load(open("/content/vortex/state.json"))
MODEL = Llama(model_path=STATE["model_path"], n_ctx=int(STATE.get("n_ctx") or %d), n_gpu_layers=int(STATE.get("gpu_layers") if STATE.get("gpu_layers") is not None else -1), n_threads=max(1, (os.cpu_count() or 4) - 1), verbose=False)
_LOCK = threading.Lock()
def chat(payload):
    messages = payload.get("messages") or [{"role": "user", "content": payload.get("prompt", "")}]
    params = {
        "messages": messages,
        "temperature": float(payload.get("temperature", %f)),
        "top_p": float(payload.get("top_p", 0.9)),
        "max_tokens": int(payload.get("max_tokens", %d)),
        "stream": False,
    }
    started = time.time()
    with _LOCK:
        result = MODEL.create_chat_completion(**params)
    choice = (result.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content") or ""
    usage = result.get("usage") or {}
    return {"content": content, "usage": usage, "latency_ms": round((time.time() - started) * 1000, 1), "model": STATE.get("model_name"), "finish_reason": choice.get("finish_reason")}
"""
open("/content/vortex_kernel.py", "w").write(KERNEL)
started = time.time()
import vortex_kernel
STATE["load_seconds"] = round(time.time() - started, 1)
STATE["loaded"] = True
json.dump(STATE, open("/content/vortex/state.json", "w"), indent=2)
print("[VORTEX_STAGE] model_loaded", json.dumps({"seconds": STATE["load_seconds"]}))
''' % (num_ctx, temperature, max_tokens)

    init_cell = '''
import json, vortex_kernel
response = vortex_kernel.chat({"messages": [{"role": "user", "content": "ping"}], "max_tokens": 4, "temperature": 0.0})
print("[VORTEX_STAGE] inference_ready", json.dumps({"latency_ms": response.get("latency_ms")}))
'''

    test_cell = '''
import json, vortex_kernel
response = vortex_kernel.chat({"messages": [{"role": "user", "content": "Write a Python function add(a, b) and run it for 2 and 3."}], "max_tokens": 128, "temperature": 0.0})
text = response.get("content") or ""
ok = bool(text.strip()) and ("def " in text or "return" in text or "5" in text)
json.dump({"ok": ok, "response": response}, open("/content/vortex_test.json", "w"), indent=2)
print("[VORTEX_STAGE] inference_test", json.dumps({"ok": ok, "latency_ms": response.get("latency_ms")}))
if not ok:
    raise RuntimeError("Тестовая генерация не дала корректный ответ")
'''

    perf_cell = '''
import json, time, vortex_kernel
samples = []
for prompt in ("def fibonacci(n):", "Write a short email about a project update.", "Explain list comprehension in one sentence."):
    result = vortex_kernel.chat({"messages": [{"role": "user", "content": prompt}], "max_tokens": 96, "temperature": 0.2})
    samples.append({"prompt": prompt, "latency_ms": result.get("latency_ms"), "usage": result.get("usage")})
with open("/content/vortex_perf.json", "w") as handle:
    json.dump(samples, handle, indent=2)
print("[VORTEX_STAGE] performance", json.dumps(samples))
'''

    integrate_cell = '''
import json, os
STATE = json.load(open("/content/vortex/state.json"))
env = json.load(open("/content/vortex_env.json")) if os.path.exists("/content/vortex_env.json") else {}
with open("/content/vortex_ready.json", "w") as handle:
    json.dump({"model_id": STATE.get("model_id"), "model_name": STATE.get("model_name"), "quant": STATE.get("quant"), "n_ctx": STATE.get("n_ctx"), "gpu_layers": STATE.get("gpu_layers"), "load_seconds": STATE.get("load_seconds"), "env": env, "ready": True, "ready_at": __import__("time").time()}, handle, indent=2)
print("[VORTEX_STAGE] ready")
print("Vortex kernel is ready. Keep this runtime alive; VortexCode will talk to it through the Colab CLI kernel.")
'''

    notebook = {
        "cells": [
            code_cell(env_cell),
            code_cell(deps_cell),
            code_cell(prep_cell),
            code_cell(download_cell),
            code_cell(optimize_cell),
            code_cell(load_cell),
            code_cell(init_cell),
            code_cell(test_cell),
            code_cell(perf_cell),
            code_cell(integrate_cell),
        ],
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3"},
            "vortex": {"generated": True, "model_id": model_id, "quant": quant, "generated_at": time.time(), "size_bytes": size_bytes},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    return notebook


def save_notebook(notebook: dict[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(notebook, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


class ColabManager:
    """High-level Colab automation: CLI, auth, sessions, notebook launch."""

    def __init__(self, cli: ColabCLI | None = None) -> None:
        self.cli = cli or ColabCLI()
        self.base_dir = paths.colab_dir()
        self.state_file = self.base_dir / "sessions.json"
        self._lock = threading.RLock()
        self._auth: ColabAuthProcess | None = None
        self._sessions: dict[str, ColabSessionRecord] = {}
        self._load_sessions()

    def _load_sessions(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for item in raw.get("sessions", []):
            if isinstance(item, dict) and item.get("name"):
                try:
                    record = ColabSessionRecord(**{k: v for k, v in item.items() if k in ColabSessionRecord.__dataclass_fields__})
                except TypeError:
                    continue
                self._sessions[record.name] = record

    def _save_sessions(self) -> None:
        try:
            payload = {"updated_at": time.time(), "sessions": [record.to_dict() for record in self._sessions.values()]}
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def status(self, check_auth: bool = True) -> dict[str, Any]:
        installed = self.cli.installed
        backend = {
            "installed": installed,
            "binary": self.cli.binary if installed else "",
            "version": self.cli.version() if installed else "",
            "commands": sorted(self.cli.commands()) if installed else [],
            "platform": sys.platform,
            "install_hint": "uv tool install google-colab-cli" if not installed else "",
            "auth": {"authenticated": None, "reason": "CLI не установлен." if not installed else "Не проверялось."},
            "sessions": [record.to_dict() for record in self._sessions.values()],
            "active_auth": self._auth.snapshot() if self._auth else None,
        }
        if not installed:
            return backend
        if sys.platform not in ("linux", "darwin"):
            backend["platform_note"] = (
                "google-colab-cli официально предназначен для Linux/macOS. "
                "На Windows используйте WSL или туннельный режим Colab (URL Ollama)."
            )
        if check_auth:
            backend["auth"] = self.auth_status()
        return backend

    def install_cli(self, on_log: Callable[[str], None] | None = None) -> dict[str, Any]:
        return self.cli.install(on_log=on_log)

    def auth_status(self, timeout: float = 12.0) -> dict[str, Any]:
        if not self.cli.installed:
            return {"authenticated": None, "reason": "CLI не установлен.", "checked_at": time.time()}
        command: list[str] = []
        if self.cli.supports("auth"):
            command = ["auth", "status"]
        elif self.cli.supports("sessions"):
            command = ["sessions"]
        elif self.cli.supports("list"):
            command = ["list"]
        elif self.cli.supports("status"):
            command = ["status"]
        if not command:
            return {
                "authenticated": None,
                "reason": "Версия CLI не предоставляет быструю команду проверки авторизации.",
                "checked_at": time.time(),
            }
        try:
            result = self.cli.run(command, timeout=timeout)
        except Exception as exc:
            text = str(exc)
            reason = (
                f"CLI не ответил на `colab {command[0]}` за {int(timeout)} с. "
                "Статус авторизации неизвестен — откройте «Авторизация Google»."
            )
            if "timed out" not in text.lower() and "не завершилась" not in text.lower():
                reason = text[:500]
            return {"authenticated": None, "reason": reason, "checked_at": time.time()}
        output = result.get("output") or ""
        lower = output.lower()
        failures = ("not authenticated", "not logged in", "login required", "authorization required", "invalid_grant", "please log in", "run `colab login`")
        success_markers = ("authenticated", "logged in", "signed in")
        needs_auth = (
            "accounts.google.com" in lower
            or "authorization url" in lower
            or "visit the following url" in lower
            or "enter the authorization code" in lower
        )
        if needs_auth:
            authenticated: bool | None = False
        elif any(marker in lower for marker in failures):
            authenticated = False
        elif any(marker in lower for marker in success_markers):
            authenticated = True
        elif result.get("ok"):
            authenticated = True
        else:
            authenticated = None
        reason = ""
        if needs_auth:
            reason = "Требуется авторизация Google. Нажмите «Авторизация Google»."
        elif authenticated is False:
            reason = "Google не авторизован."
        elif authenticated is True:
            reason = "Google авторизован."
        return {
            "authenticated": authenticated,
            "reason": reason,
            "returncode": result.get("returncode"),
            "output": output[-1500:],
            "command": command,
            "checked_at": time.time(),
        }

    def start_auth(self) -> dict[str, Any]:
        if not self.cli.installed:
            try:
                self.cli.install()
            except Exception as exc:
                raise ColabNotInstalled(
                    "Не удалось автоматически установить google-colab-cli: "
                    f"{exc}. Установите вручную: uv tool install google-colab-cli"
                ) from exc
        if not self.cli.installed:
            raise ColabNotInstalled("google-colab-cli не найден после установки.")
        if self._auth and self._auth.snapshot().get("running"):
            return self._auth.snapshot()
        self._auth = ColabAuthProcess(self.cli)
        self._auth.start()
        time.sleep(0.5)
        return self._auth.snapshot()

    def submit_auth_code(self, code: str) -> dict[str, Any]:
        if self._auth is None:
            raise ColabError("Авторизация не запущена.")
        self._auth.submit_code(code)
        deadline = time.time() + 3
        while time.time() < deadline:
            snapshot = self._auth.snapshot()
            if not snapshot.get("running"):
                break
            time.sleep(0.2)
        return self._auth.snapshot()

    def wait_auth(self, timeout: float = 120.0) -> dict[str, Any]:
        if self._auth is None:
            raise ColabError("Авторизация не запущена.")
        return self._auth.wait(timeout=timeout)

    def logout(self) -> dict[str, Any]:
        if not self.cli.supports("logout"):
            raise ColabUnsupported("Команда logout не поддерживается установленной версией CLI.")
        result = self.cli.run(["logout"], timeout=60)
        with self._lock:
            self._sessions.clear()
            self._save_sessions()
        return result

    def _session_flag(self, command: str) -> str:
        return self.cli.supports_option(command, "--session", "-s")

    def create_session(self, name: str, device: str = "auto", timeout: float = 420.0) -> dict[str, Any]:
        if not self.cli.installed:
            raise ColabNotInstalled("Google Colab CLI не установлен.")
        if not self.cli.supports("new"):
            raise ColabUnsupported("Установленная версия Colab CLI не поддерживает команду new.")
        args = ["new"]
        name_flag = self.cli.supports_option("new", "--name", "--session-name", "--session", "-s")
        if name_flag:
            args += [name_flag, name]
        device = (device or "auto").lower()
        if device in ("gpu", "t4") and self.cli.supports_option("new", "--gpu"):
            args += ["--gpu", "T4"]
        elif device == "tpu" and self.cli.supports_option("new", "--tpu"):
            args += ["--tpu"]
        elif device in ("cpu",) and self.cli.supports_option("new", "--cpu"):
            args += ["--cpu"]
        elif device == "auto":
            if self.cli.supports_option("new", "--gpu"):
                args += ["--gpu", "T4"]
        detach = self.cli.supports_option("new", "--detach", "--background")
        if detach:
            args.append(detach)
        result = self.cli.run(args, timeout=timeout)
        if not result.get("ok"):
            output = result.get("output") or ""
            if any(marker in output.lower() for marker in ("not authenticated", "login", "authorize", "401")):
                raise ColabNotAuthenticated("Нужна авторизация Google. Откройте авторизацию в разделе Google Colab.")
            if any(marker in output.lower() for marker in ("allocation refused", "too many active sessions", "capacity")):
                stale = [s for s in self.list_sessions(refresh=True) if s.get("name") != name]
                if stale:
                    oldest = sorted(stale, key=lambda s: s.get("created_at") or 0)[0]
                    try:
                        self.stop(oldest["name"])
                    except Exception:
                        pass
                    result = self.cli.run(args, timeout=timeout)
                    output = result.get("output") or ""
                    if not result.get("ok"):
                        raise ColabError(f"Не удалось создать Colab-сессию после освобождения старой: {output[-800:]}")
                else:
                    raise ColabError(f"Не удалось создать Colab-сессию: {output[-800:]}")
            else:
                raise ColabError(f"Не удалось создать Colab-сессию: {output[-800:]}")
        output = result.get("output") or ""
        session_name = name
        match = re.search(r"(?:session|runtime)\s+['\"]?([A-Za-z0-9._-]{3,})", output, re.IGNORECASE)
        if match and not name_flag:
            session_name = match.group(1)
        record = ColabSessionRecord(name=session_name, device=device, accelerator=device.upper() if device in ("gpu", "tpu") else "", status="created")
        with self._lock:
            self._sessions[session_name] = record
            self._save_sessions()
        return {"ok": True, "session": record.to_dict(), "output": output[-1500:]}

    def list_sessions(self, refresh: bool = True) -> list[dict[str, Any]]:
        if refresh and self.cli.installed and self.cli.supports("sessions"):
            try:
                result = self.cli.run(["sessions"], timeout=45)
                output = result.get("output") or ""
                lower = output.lower()
                auth_needed = (
                    not result.get("ok")
                    and ("accounts.google.com" in lower or "authorization" in lower or "login" in lower)
                )
                if not auth_needed:
                    now = time.time()
                    changed = False
                    for record in self._sessions.values():
                        if record.name in output:
                            record.status = "active"
                            record.last_seen = now
                            changed = True
                        elif record.status not in ("stopped", "error", "created", "stale"):
                            record.status = "stale"
                            changed = True
                    if changed:
                        self._save_sessions()
            except ColabError:
                pass
        records = {record.name: record.to_dict() for record in self._sessions.values()}
        return sorted(records.values(), key=lambda r: r.get("created_at", 0), reverse=True)

    def _with_session(self, command: str, session: str, extra: list[str], timeout: float = 120.0, input_text: str | None = None) -> dict[str, Any]:
        if not self.cli.installed:
            raise ColabNotInstalled("Google Colab CLI не установлен.")
        if not self.cli.supports(command):
            raise ColabUnsupported(f"Команда {command} не поддерживается установленной версией CLI.")
        flag = self._session_flag(command)
        args = [command]
        if flag:
            args += [flag, session]
        args += extra
        return self.cli.run(args, timeout=timeout, input_text=input_text)

    def upload(self, session: str, local_path: Path, remote_path: str) -> dict[str, Any]:
        if not local_path.is_file():
            raise ColabError(f"Файл не найден: {local_path}")
        extra: list[str] = []
        destination_flag = self.cli.supports_option("upload", "--to", "--destination", "--remote")
        if destination_flag:
            extra += [destination_flag, remote_path, str(local_path)]
        else:
            extra += [str(local_path), remote_path]
        return self._with_session("upload", session, extra, timeout=300)

    def download(self, session: str, remote_path: str, local_path: Path) -> dict[str, Any]:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        extra: list[str] = []
        destination_flag = self.cli.supports_option("download", "--to", "--destination", "--local")
        if destination_flag:
            extra += [destination_flag, str(local_path), remote_path]
        else:
            extra += [remote_path, str(local_path)]
        return self._with_session("download", session, extra, timeout=300)

    def exec_python(
        self,
        session: str,
        code: str | None = None,
        file: Path | None = None,
        timeout: float = 600.0,
        on_line: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        if file is None and code is None:
            raise ColabError("Нужен Python-код или файл для исполнения.")
        temp_path: Path | None = None
        code_flag = self.cli.supports_option("exec", "--code", "-c")
        file_flag = self.cli.supports_option("exec", "--file", "-f", "--notebook")
        extra: list[str] = []
        timeout_flag = self.cli.supports_option("exec", "--timeout")
        if timeout_flag:
            extra += [timeout_flag, str(max(60, int(timeout)))]
        if code is not None and code_flag:
            extra += [code_flag, code]
        else:
            if file is None:
                fd, name = tempfile.mkstemp(prefix="vortex-colab-", suffix=".py")
                os.close(fd)
                temp_path = Path(name)
                temp_path.write_text(code or "", encoding="utf-8")
                file = temp_path
            if file_flag:
                extra += [file_flag, str(file)]
            else:
                extra += [str(file)]
        try:
            command = "exec"
            if not self.cli.supports(command):
                raise ColabUnsupported("Команда exec не поддерживается установленной версией CLI.")
            flag = self._session_flag(command)
            args = [command]
            if flag:
                args += [flag, session]
            args += extra
            return self.cli.run(args, timeout=timeout, on_line=on_line)
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def restart_kernel(self, session: str) -> dict[str, Any]:
        return self._with_session("restart-kernel", session, [], timeout=120)

    def stop(self, session: str) -> dict[str, Any]:
        result = self._with_session("stop", session, [], timeout=120)
        not_found = "not found" in (result.get("output") or "").lower()
        with self._lock:
            record = self._sessions.get(session)
            if record:
                if not_found:
                    self._sessions.pop(session, None)
                else:
                    record.status = "stopped"
                    record.last_seen = time.time()
                self._save_sessions()
        return result

    def notebook(self, session: str) -> dict[str, Any]:
        record = self._sessions.get(session)
        if record is None or not record.notebook_path:
            raise ColabError(f"Notebook для сессии {session} не найден.")
        path = Path(record.notebook_path)
        if not path.is_file():
            raise ColabError(f"Файл notebook отсутствует: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ColabError(f"Не удалось прочитать notebook: {exc}") from exc
        return {"session": session, "path": str(path), "notebook": data, "cells": len(data.get("cells", []))}

    def usage(self, session: str | None = None) -> dict[str, Any]:
        if not self.cli.supports("usage"):
            raise ColabUnsupported("Команда usage не поддерживается установленной версией CLI.")
        args = ["usage"]
        if session and self._session_flag("usage"):
            args += [self._session_flag("usage"), session]
        return self.cli.run(args, timeout=60)

    def logs(self, session: str, save: bool = True) -> dict[str, Any]:
        if not self.cli.supports("log"):
            raise ColabUnsupported("Команда log не поддерживается установленной версией CLI.")
        flag = self._session_flag("log")
        args = ["log"]
        if flag:
            args += [flag, session]
        else:
            args.append(session)
        result = self.cli.run(args, timeout=120)
        if save:
            log_path = paths.logs_dir() / f"colab-{session}.log"
            log_path.write_text(result.get("output") or "", encoding="utf-8")
            with self._lock:
                record = self._sessions.get(session)
                if record:
                    record.log_path = str(log_path)
                    self._save_sessions()
            result["log_path"] = str(log_path)
        return result

    def install_packages(self, session: str, packages: list[str]) -> dict[str, Any]:
        if not packages:
            return {"ok": True, "output": "nothing to install"}
        return self._with_session("install", session, packages, timeout=1800)

    def recover(self) -> dict[str, Any]:
        self.list_sessions(refresh=True)
        removed: list[str] = []
        stopped: list[str] = []
        with self._lock:
            for name, record in list(self._sessions.items()):
                if record.status == "stale":
                    if not record.model_id:
                        self._sessions.pop(name, None)
                        removed.append(name)
                    else:
                        record.status = "stopped"
                        record.error = "Сессия не найдена на сервере Colab."
                        stopped.append(name)
                elif record.status in ("created", "stopped") and not record.model_id:
                    self._sessions.pop(name, None)
                    removed.append(name)
                elif record.status == "running":
                    record.status = "unknown"
            self._save_sessions()
        return {
            "sessions": self.list_sessions(refresh=False),
            "recovered": len(stopped),
            "removed_stale": removed,
            "stopped_stale": stopped,
            "auth": self.auth_status(),
        }

    def launch(
        self,
        model: Any,
        variant: Any,
        settings: Any,
        session_name: str,
        device: str = "auto",
        on_stage: Callable[[str, str, dict[str, Any] | None], None] | None = None,
        timeout: float = 3600.0,
    ) -> dict[str, Any]:
        """Full autopilot pipeline executed synchronously (call from a job thread)."""

        def stage(name: str, message: str = "", **extra: Any) -> None:
            if on_stage:
                try:
                    on_stage(name, message, extra or None)
                except Exception:
                    pass

        if not self.cli.installed:
            stage("installing_cli", "Google Colab CLI не найден — устанавливаю автоматически…")
            try:
                installed = self.cli.install(on_log=lambda line: stage("installing_cli", str(line)))
            except Exception as exc:
                raise ColabError(
                    "Не удалось автоматически установить google-colab-cli: "
                    f"{exc}. Установите вручную: uv tool install google-colab-cli"
                ) from exc
            if not self.cli.installed:
                raise ColabError(
                    "google-colab-cli установлен, но команда colab не найдена. "
                    "Проверьте PATH или установите вручную: uv tool install google-colab-cli"
                )
            stage("installing_cli", f"CLI готов: {installed.get('version') or self.cli.binary}")
        stage("checking_auth", "Проверяю авторизацию Google…")
        auth = self.auth_status()
        if auth.get("authenticated") is False:
            raise ColabNotAuthenticated(
                "Google не авторизован. Откройте раздел Google Colab и завершите OAuth-авторизацию."
            )
        stage("creating_runtime", f"Создаю сессию {session_name}…")
        created = self.create_session(session_name, device=device)
        session = created["session"]["name"]
        record = self._sessions.get(session)
        if record:
            record.model_id = getattr(model, "id", "")
            record.model_name = getattr(model, "name", "")
            record.status = "running"
            self._save_sessions()
        notebook = generate_notebook(model, variant, settings=settings)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{getattr(model, 'id', 'model')}-{getattr(variant, 'quant', 'q')}")
        run_dir = self.base_dir / "runs" / f"{safe}-{int(time.time())}"
        run_dir.mkdir(parents=True, exist_ok=True)
        notebook_path = save_notebook(notebook, run_dir / "vortex_autopilot.ipynb")
        if record:
            record.notebook_path = str(notebook_path)
            self._save_sessions()
        remote_notebook = f"/content/{notebook_path.name}"
        stage("uploading_notebook", f"Передаю {notebook_path.name} в Colab…")
        try:
            upload = self.upload(session, notebook_path, remote_notebook)
            if not upload.get("ok"):
                stage("uploading_notebook", "Копия notebook не загружена; исполняю локальный файл удалённо.")
        except ColabUnsupported:
            stage("uploading_notebook", "Загрузка файлов не поддерживается CLI; исполняю локальный файл удалённо.")
        stage("executing_notebook", "Запускаю notebook на удалённой среде…")
        started = time.time()
        streamed: list[str] = []

        def on_exec_line(line: str) -> None:
            streamed.append(line)
            if len(streamed) > 4000:
                streamed[:2000] = []
            match = STAGE_RE.search(line)
            if match:
                stage(match.group(1), line.strip())
            elif line.strip():
                stage("executing_notebook", line.strip()[:300])

        exec_result = self.exec_python(session, file=notebook_path, timeout=timeout, on_line=on_exec_line)
        output = exec_result.get("output") or "\n".join(streamed)

        def transient_runtime(text: str) -> bool:
            low = (text or "").lower()
            return any(marker in low for marker in ("503", "service unavailable", "httpstatuserror", "kernels", "connection reset", "temporarily unavailable"))

        if not exec_result.get("ok") and transient_runtime(output):
            stage("recovering_runtime", "Colab временно вернул 503/недоступное ядро — перезапускаю kernel…")
            restart = None
            try:
                restart = self.restart_kernel(session)
            except Exception as exc:
                restart = {"ok": False, "output": str(exc)}
            if restart and restart.get("ok"):
                time.sleep(2.0)
                streamed.clear()
                exec_result = self.exec_python(session, file=notebook_path, timeout=timeout, on_line=on_exec_line)
                output = exec_result.get("output") or "\n".join(streamed)
            if not exec_result.get("ok") and transient_runtime(output):
                raise ColabError(
                    "Colab временно недоступен (503 Service Unavailable / kernel unavailable). "
                    "Это ограничение бесплатного Colab, а не ошибка проекта. "
                    "Сессия будет остановлена — повторите Launch через 1–2 минуты."
                )
        elapsed = time.time() - started
        for line in output.splitlines():
            match = STAGE_RE.search(line)
            if match:
                stage(match.group(1), line.strip())
        try:
            (run_dir / "remote.log").write_text(output, encoding="utf-8")
        except OSError:
            pass
        artifacts: list[str] = []
        ready_data: dict[str, Any] = {}
        local_output_notebook = notebook_path.with_name(notebook_path.stem + "_output.ipynb")
        if local_output_notebook.exists():
            try:
                shutil.copy2(local_output_notebook, run_dir / "notebook_output.ipynb")
                artifacts.append(str(run_dir / "notebook_output.ipynb"))
            except OSError:
                pass
        for remote_name in ("vortex_env.json", "vortex_test.json", "vortex_perf.json", "vortex_ready.json"):
            local_path = run_dir / remote_name
            try:
                downloaded = self.download(session, f"/content/{remote_name}", local_path)
                if downloaded.get("ok") and local_path.exists():
                    artifacts.append(str(local_path))
            except (ColabError, ColabUnsupported):
                continue
        if not exec_result.get("ok"):
            raise ColabError(f"Remote notebook завершился ошибкой:\n{output[-1500:]}")
        stage("testing_inference", "Проверяю генерацию через удалённое ядро…")
        test = ColabKernelProvider(
            getattr(model, "id", "model"),
            getattr(model, "name", "model"),
            config={"manager": self, "session": session},
        ).test()
        if not test.get("ok"):
            raise ColabError(f"Тест удалённой модели не прошёл: {test.get('error')}")
        stage("ready", "Colab-модель готова.", latency_ms=test.get("latency_ms"), session=session)
        for artifact in artifacts:
            if artifact.endswith("vortex_ready.json"):
                try:
                    ready_data = json.loads(Path(artifact).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    ready_data = {}
        if record:
            record.status = "ready"
            env_data: dict[str, Any] = {}
            for artifact in artifacts:
                if artifact.endswith("vortex_env.json"):
                    try:
                        env_data = json.loads(Path(artifact).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        env_data = {}
            record.hardware = {"test": test, "env": env_data, "ready": ready_data}
            self._save_sessions()
        return {
            "ok": True,
            "session": session,
            "notebook_path": str(notebook_path),
            "output": output[-3000:],
            "test": test,
            "elapsed_seconds": round(elapsed, 1),
            "log_path": str(run_dir / "remote.log"),
            "artifacts": artifacts,
            "n_ctx": int(ready_data.get("n_ctx") or 0),
            "ready": ready_data,
        }


class ColabKernelProvider:
    """Chat through a persistent remote Colab kernel via the CLI."""

    source = "colab"

    def __init__(self, model_id: str, name: str, config: dict[str, Any] | None = None) -> None:
        self.model_id = model_id
        self.name = name
        self.config = config or {}
        self.manager: ColabManager = self.config.get("manager") or ColabManager()
        self.session: str = self.config.get("session", "")
        self.model_name = self.config.get("model_name", name)
        self.context_window = int(self.config.get("context") or self.config.get("n_ctx") or 4096)
        self.last_stats: dict[str, Any] = {}
        self._remote_dir_ready = False

    def is_available(self) -> tuple[bool, str]:
        if not self.session:
            return False, "Не указана Colab-сессия."
        if not self.manager.cli.installed:
            return False, "Google Colab CLI не установлен."
        record = self.manager._sessions.get(self.session)
        if record and record.status in ("stopped", "failed"):
            return False, f"Сессия {self.session}: {record.status}."
        return True, f"Сессия {self.session} настроена (проверка по запросу)."

    def _run_remote(self, payload: dict[str, Any], timeout: float = 600.0) -> dict[str, Any]:
        if not self._remote_dir_ready:
            prep = self.manager.exec_python(
                self.session,
                code="import os; os.makedirs('/content/vortex_requests', exist_ok=True); print('VORTEX_DIR_READY')",
                timeout=120,
            )
            if not prep.get("ok"):
                raise ColabError(
                    f"Не удалось подготовить директорию запросов в Colab: {(prep.get('output') or '')[-400:]}"
                )
            self._remote_dir_ready = True
        request_path = paths.colab_dir() / "requests" / f"req-{int(time.time() * 1000)}.json"
        request_path.parent.mkdir(parents=True, exist_ok=True)
        request_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        remote_request = f"/content/vortex_requests/{request_path.name}"
        remote_result = f"/content/vortex_requests/{request_path.stem}.result.json"
        upload = self.manager.upload(self.session, request_path, remote_request)
        if not upload.get("ok"):
            raise ColabError(f"Не удалось передать запрос в Colab: {(upload.get('output') or '')[-400:]}")
        script = (
            "import json\n"
            "import vortex_kernel\n"
            f"payload = json.load(open({remote_request!r}, encoding='utf-8'))\n"
            "result = vortex_kernel.chat(payload)\n"
            f"open({remote_result!r}, 'w', encoding='utf-8').write(json.dumps(result))\n"
            "print('VORTEX_RESULT_READY')\n"
        )
        exec_result = self.manager.exec_python(self.session, code=script, timeout=timeout)
        if not exec_result.get("ok"):
            raise ColabError(f"Удалённое исполнение не удалось: {(exec_result.get('output') or '')[-600:]}")
        local_result = request_path.with_suffix(".result.json")
        download = self.manager.download(self.session, remote_result, local_result)
        if not download.get("ok") or not local_result.exists():
            raise ColabError("Не удалось получить результат из Colab.")
        try:
            data = json.loads(local_result.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ColabError(f"Некорректный результат Colab: {exc}") from exc
        finally:
            for path in (request_path, local_result):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        return data if isinstance(data, dict) else {"content": str(data)}

    def _fit_messages(self, messages: list[dict[str, Any]], max_tokens: int) -> list[dict[str, Any]]:
        budget = max(512, self.context_window - max(128, max_tokens) - 128)
        cleaned = [
            {"role": str(m.get("role", "user")), "content": str(m.get("content", ""))}
            for m in messages
            if isinstance(m, dict)
        ]
        def estimate(text: str) -> int:
            return max(1, len(text) // 3 + 1)
        system = [m for m in cleaned if m["role"] == "system"][:1]
        others = [m for m in cleaned if m not in system]
        used = sum(estimate(m["content"]) for m in system)
        selected: list[dict[str, Any]] = []
        for message in reversed(others):
            tokens = estimate(message["content"])
            if used + tokens <= budget:
                selected.append(message)
                used += tokens
                continue
            remaining = budget - used
            if remaining > 64:
                truncated = dict(message)
                truncated["content"] = message["content"][: remaining * 3] + "\n…[сокращено под контекст]"
                selected.append(truncated)
            break
        if not selected and others:
            last = dict(others[-1])
            last["content"] = last["content"][: max(200, budget * 3)]
            selected.append(last)
        return system + list(reversed(selected))

    def chat(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        from .providers import ChatResult

        max_tokens = int(params.get("max_tokens", 2048))
        fitted = self._fit_messages(messages, max_tokens)
        payload = {
            "messages": fitted,
            "temperature": float(params.get("temperature", 0.2)),
            "max_tokens": max_tokens,
            "top_p": float(params.get("top_p", 0.9)),
        }
        data = self._run_remote(payload, timeout=float(params.get("timeout", 600.0)))
        self.last_stats = data.get("usage") or {}
        return ChatResult(
            content=str(data.get("content") or ""),
            provider="Google Colab",
            model=str(data.get("model") or self.model_name),
            usage=dict(data.get("usage") or {}),
            latency_ms=float(data.get("latency_ms") or 0.0),
            raw=data,
        )

    def test(self, prompt: str = "Reply with the single word OK.") -> dict[str, Any]:
        started = time.perf_counter()
        try:
            result = self.chat([{"role": "user", "content": prompt}], max_tokens=16, temperature=0.0)
            return {
                "ok": bool(result.content.strip()),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "response": result.content[:200],
                "checked_at": time.time(),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:500], "checked_at": time.time()}

    def stream_chat(self, messages: list[dict[str, Any]], **params: Any) -> Iterator[str]:
        result = self.chat(messages, **params)
        if result.content:
            yield result.content
