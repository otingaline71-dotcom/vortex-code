#!/usr/bin/env python3
"""VortexCode — single-file full launcher.

This is the only file you need to run. On a cold machine it:

1. checks the Python version (3.10+);
2. checks the required packages and, if missing, creates/repairs ``.venv`` and
   installs ``requirements.txt``;
3. re-executes itself inside that environment;
4. runs the 20–30 s boot animation + fastfetch system card;
5. starts the local Client Port server and the interactive OpenCode / EnIGMA
   terminal shell.

Usage
-----
    python3 main.py                  # full launch (boot + card + Client Port + shell)
    python3 main.py --quick          # same, without the long animation
    python3 main.py --no-boot        # start the shell directly
    python3 main.py solve equations.txt --lean
    python3 main.py boot|sysinfo|doctor|run|server|verify|setup|plugins|update|nlp ...

Every subcommand is forwarded to the packaged CLI, so ``main.py`` is the single
entry point for the whole harness. The heavy agent engine stays in ``src/``
(that keeps it testable), but you never need a second launcher file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

ROOT_DIR = Path(__file__).resolve().parent
SRC_DIR = ROOT_DIR / "src"
for _path in (ROOT_DIR, SRC_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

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
_GLOBAL_FLAGS = {"--quick", "--fast", "--no-boot", "--no-animation", "--auto-os"}
_BOOT_COMMANDS = {"boot", "fastfetch"}
_BOOTSTRAP_ENV = "_VORTEX_MAIN_BOOTSTRAPPED"


def log(message: str) -> None:
    print(f"[VortexCode] {message}", flush=True)


def fail(message: str, code: int = 1) -> NoReturn:
    print(f"[VortexCode] ОШИБКА: {message}", file=sys.stderr, flush=True)
    raise SystemExit(code)


# ---------------------------------------------------------------------------
# Self-bootstrap (standard library only, so it works before deps exist)
# ---------------------------------------------------------------------------
def _probe_python(python: str | Path) -> tuple[int, int] | None:
    try:
        result = subprocess.run(
            [str(python), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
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


def _has_modules(python: str | Path) -> bool:
    code = "import " + ", ".join(REQUIRED_MODULES)
    try:
        result = subprocess.run(
            [str(python), "-c", code],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return result.returncode == 0


def _venv_python(root: Path) -> Path:
    if os.name == "nt":
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def _find_base_python() -> str:
    if (_probe_python(sys.executable) or (0, 0)) >= MIN_PYTHON:
        return sys.executable
    names = [f"python3.{minor}" for minor in range(15, 9, -1)]
    names += ["python3", "python"]
    if os.name == "nt":
        names.append("py")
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


def _create_venv(root: Path) -> None:
    base = _find_base_python()
    log(f"Создаю виртуальное окружение через {base} …")
    code = subprocess.call([base, "-m", "venv", str(root / ".venv")])
    if code != 0 or not _venv_python(root).exists():
        fail(
            "не удалось создать .venv. На Debian/Ubuntu установите пакет "
            "python3-venv и повторите."
        )


def _install_dependencies(python: Path, root: Path) -> None:
    requirements = root / "requirements.txt"
    if not requirements.is_file():
        fail(f"не найден файл зависимостей: {requirements}")
    log("Устанавливаю зависимости VortexCode (первый запуск) …")
    for extra in ((), ("--no-cache-dir",)):
        code = subprocess.call(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                *extra,
                "-r",
                str(requirements),
            ]
        )
        if code == 0 and _has_modules(python):
            return
    fail(
        "не удалось установить зависимости. Проверьте интернет/прокси и запустите "
        "снова. Принудительно: удалите .venv и повторите python3 main.py."
    )


def ensure_runtime() -> None:
    """Make sure the current interpreter can import every runtime dependency."""

    if os.environ.get("VORTEX_MAIN_NO_BOOTSTRAP") == "1":
        return
    if _has_modules(sys.executable):
        return
    if os.environ.get(_BOOTSTRAP_ENV) == "1":
        fail(
            "зависимости всё ещё недоступны после bootstrap. Удалите .venv и "
            "повторите python3 main.py."
        )

    venv_python = _venv_python(ROOT_DIR)
    if not venv_python.exists():
        _create_venv(ROOT_DIR)
    if not _has_modules(venv_python):
        _install_dependencies(venv_python, ROOT_DIR)
    if not _has_modules(venv_python):
        fail("интерпретатор .venv не видит зависимости после установки.")

    env = os.environ.copy()
    env[_BOOTSTRAP_ENV] = "1"
    env["PYTHONPATH"] = str(SRC_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    log("Перезапускаю в .venv …")
    os.execve(
        str(venv_python),
        [str(venv_python), str(Path(__file__).resolve()), *sys.argv[1:]],
        env,
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def run_boot(quick: bool = False) -> None:
    """Run the harness boot (animation + fastfetch card) before the shell."""

    from vortexcode.launcher.boot import run_harness_boot

    run_harness_boot(
        port=8765,
        colab_url="auto",
        mode="hybrid",
        workspace=Path.cwd(),
        quick=True if quick else None,
        force=not quick,
        show_card=True,
        summary=False,
    )


def run_cli(argv: list[str]) -> None:
    """Delegate a subcommand to the packaged CLI."""

    sys.argv = [sys.argv[0], *argv]
    from vortexcode.launcher.cli import main as cli_main

    cli_main()


def main() -> None:
    if sys.version_info < MIN_PYTHON:
        fail(
            f"нужен Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+, "
            f"сейчас {sys.version.split()[0]}. Установите Python и повторите."
        )

    ensure_runtime()

    argv = list(sys.argv[1:])
    global_flags = [arg for arg in argv if arg in _GLOBAL_FLAGS]
    rest = [arg for arg in argv if arg not in _GLOBAL_FLAGS]
    quick = "--quick" in global_flags or "--fast" in global_flags
    no_boot = "--no-boot" in global_flags or "--no-animation" in global_flags
    if "--auto-os" in global_flags:
        os.environ["VORTEX_OS_AUTO"] = "1"

    if rest:
        if quick and rest[0] in _BOOT_COMMANDS:
            rest = [rest[0], "quick", *rest[1:]]
        run_cli(rest)
        return

    if not no_boot:
        try:
            run_boot(quick=quick)
        except KeyboardInterrupt:
            print("\n[VortexCode] запуск прерван.", file=sys.stderr)
            return
        except Exception as exc:  # the shell must stay usable if the card fails
            os.environ.setdefault("VORTEX_BOOT_QUICK", "1")
            print(
                f"[VortexCode] boot-карточка недоступна: {exc}. "
                "Запускаю оболочку без неё.",
                file=sys.stderr,
            )
    else:
        os.environ["VORTEX_BOOT_DISABLE"] = "1"

    run_cli(["shell"])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[VortexCode] остановлено пользователем.", file=sys.stderr)
        raise SystemExit(130) from None
