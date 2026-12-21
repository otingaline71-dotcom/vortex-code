#!/usr/bin/env python3
"""VortexCode — universal single-file launcher.

One file, any OS. On first run it locates the project, creates/repairs a
virtual environment, installs every dependency from ``requirements.txt`` and
then starts VortexCode. Later runs reuse the environment and start instantly.

Usage
-----
    python VortexCode.py                 # full app (TUI shell + Client Port)
    python VortexCode.py doctor          # run diagnostics
    python VortexCode.py server          # only Client Port + web panel
    python VortexCode.py run -m cybersec -p "..."
    python VortexCode.py --reinstall     # force reinstall dependencies
    python VortexCode.py --bootstrap-only # install deps, do not start
    python VortexCode.py --help          # VortexCode CLI help

All arguments that are not launcher flags are forwarded to ``vortexcode``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

MIN_PYTHON = (3, 10)
REQUIRED_MODULES = (
    "pydantic",
    "yaml",
    "jinja2",
    "requests",
    "rich",
    "fastapi",
    "uvicorn",
    "prompt_toolkit",
    "textual",
)
LAUNCHER_FLAGS = {"--reinstall", "--vx-reinstall", "--fresh", "--bootstrap-only"}

IS_WINDOWS = os.name == "nt"


def log(message: str) -> None:
    print(f"[VortexCode] {message}", flush=True)


def fail(message: str, code: int = 1) -> NoReturn:
    print(f"[VortexCode] ОШИБКА: {message}", file=sys.stderr, flush=True)
    raise SystemExit(code)


def _is_project_root(path: Path) -> bool:
    return (path / "src" / "vortexcode" / "__init__.py").is_file()


def find_project_root() -> Path:
    """Locate the VortexCode project that contains ``src/vortexcode``."""
    env_home = os.environ.get("VORTEX_HOME")
    if env_home:
        candidate = Path(env_home).expanduser().resolve()
        if _is_project_root(candidate):
            return candidate

    script_dir = Path(__file__).resolve().parent
    starts = [script_dir, Path.cwd().resolve()]
    for start in starts:
        for candidate in (start, *start.parents):
            if _is_project_root(candidate):
                return candidate

    fail(
        "не найден проект VortexCode (нет src/vortexcode).\n"
        "Положите этот файл в корень проекта или задайте переменную VORTEX_HOME."
    )
    raise AssertionError("unreachable")


def _probe_python(python: str | Path) -> tuple[int, int] | None:
    try:
        result = subprocess.run(
            [
                str(python),
                "-c",
                "import sys; print('%d.%d' % sys.version_info[:2])",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if result.returncode != 0:
        return None
    try:
        major, minor = result.stdout.strip().split(".")
        return int(major), int(minor)
    except ValueError:
        return None


def find_base_python() -> str:
    """Return a Python interpreter >= 3.10 to build the venv from."""
    if (_probe_python(sys.executable) or (0, 0)) >= MIN_PYTHON:
        return sys.executable

    names = [f"python3.{minor}" for minor in range(15, 9, -1)]
    names += ["python3", "python"]
    if IS_WINDOWS:
        names += ["py"]

    for name in names:
        found = shutil.which(name)
        if not found:
            continue
        version = _probe_python(found)
        if version and version >= MIN_PYTHON:
            return found

    fail(
        f"нужен Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+, но подходящий интерпретатор "
        "не найден. Установите Python и повторите запуск."
    )
    raise AssertionError("unreachable")


def venv_python(root: Path) -> Path:
    if IS_WINDOWS:
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def _run(command: list[str], cwd: Path | None = None) -> int:
    log("$ " + " ".join(command))
    try:
        return subprocess.call([str(part) for part in command], cwd=str(cwd) if cwd else None)
    except FileNotFoundError:
        return 127


def _deps_importable(python: Path) -> bool:
    code = "import " + ", ".join(REQUIRED_MODULES)
    result = subprocess.run(
        [str(python), "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def _pip_works(python: Path) -> bool:
    result = subprocess.run(
        [str(python), "-m", "pip", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def venv_healthy(python: Path) -> bool:
    if not python.exists():
        return False
    if _probe_python(python) is None:
        return False
    return _deps_importable(python) and _pip_works(python)


def _set_aside_broken_venv(root: Path) -> None:
    venv_dir = root / ".venv"
    if not venv_dir.exists():
        return
    backup = root / f".venv.broken-{time.strftime('%Y%m%d-%H%M%S')}"
    log(f"Старое окружение непригодно, откладываю его в {backup.name}")
    try:
        venv_dir.rename(backup)
    except OSError:
        shutil.rmtree(venv_dir, ignore_errors=True)


def create_venv(root: Path) -> Path:
    base = find_base_python()
    log(f"Создаю виртуальное окружение через {base}")
    code = _run([base, "-m", "venv", str(root / ".venv")])
    python = venv_python(root)
    if code != 0 or not python.exists():
        _set_aside_broken_venv(root)
        code = _run([base, "-m", "venv", str(root / ".venv")])
    if code != 0 or not venv_python(root).exists():
        fail(
            "не удалось создать .venv. На Debian/Ubuntu установите пакет python3-venv."
        )
    return venv_python(root)


def install_dependencies(python: Path, root: Path) -> None:
    requirements = root / "requirements.txt"
    if not requirements.is_file():
        fail(f"не найден файл зависимостей: {requirements}")

    log("Обновляю pip (это безопасно и быстро)…")
    _run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--upgrade",
            "pip",
            "--disable-pip-version-check",
            "-q",
        ]
    )

    log("Устанавливаю зависимости VortexCode…")
    code = _run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "-r",
            str(requirements),
        ]
    )
    if code != 0:
        log("Повторная попытка установки без кэша…")
        code = _run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "--disable-pip-version-check",
                "-r",
                str(requirements),
            ]
        )
    if code != 0 or not _deps_importable(python):
        fail(
            "не удалось установить зависимости. Проверьте интернет/прокси и "
            "запустите снова с флагом --reinstall."
        )


def ensure_environment(root: Path, force_reinstall: bool) -> Path:
    python = venv_python(root)

    if python.exists() and _probe_python(python) is not None:
        if force_reinstall or not venv_healthy(python):
            install_dependencies(python, root)
        else:
            log("Окружение готово.")
        return python

    if (root / ".venv").exists():
        _set_aside_broken_venv(root)

    python = create_venv(root)
    install_dependencies(python, root)
    return python


def launch(python: Path, root: Path, args: list[str]) -> int:
    env = os.environ.copy()
    src_dir = str(root / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = src_dir + (os.pathsep + existing if existing else "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    command = [str(python), "-m", "vortexcode", *args]
    log("Запускаю VortexCode…")
    try:
        return subprocess.call(command, cwd=str(root), env=env)
    except KeyboardInterrupt:
        return 130


def main() -> None:
    argv = sys.argv[1:]
    force_reinstall = any(flag in argv for flag in ("--reinstall", "--vx-reinstall", "--fresh"))
    bootstrap_only = "--bootstrap-only" in argv

    app_args = [arg for arg in argv if arg not in LAUNCHER_FLAGS]

    root = find_project_root()
    log(f"Проект: {root}")
    log(f"Python: {sys.version.split()[0]} ({sys.executable})")

    python = ensure_environment(root, force_reinstall)

    if bootstrap_only:
        log("Готово: зависимости установлены.")
        return

    raise SystemExit(launch(python, root, app_args))


if __name__ == "__main__":
    main()
