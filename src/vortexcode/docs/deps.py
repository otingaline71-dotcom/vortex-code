"""Automatic installation of optional Python dependencies used by document tools.

When a tool needs a package that is missing in the *current interpreter* (e.g.
python-pptx), we try to install it on the fly into that interpreter's environment.
If that fails (no pip / no network / permissions), we return a clear message so the
agent/user can install it manually — never a silent failure.
"""

from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys


def has_module(import_name: str) -> bool:
    try:
        return importlib.util.find_spec(import_name) is not None
    except (ImportError, ValueError):
        return False


def ensure_dependency(
    pip_name: str, import_name: str | None = None, timeout: int = 180
) -> tuple[bool, str]:
    """Ensure ``import_name`` is importable, auto-installing ``pip_name`` if needed.

    Returns ``(ok, message)``.
    """
    import_name = import_name or pip_name.replace("-", "_")
    if has_module(import_name):
        return True, f"{import_name} уже установлен"

    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--quiet",
        "--disable-pip-version-check",
        "--no-input",
        pip_name,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return False, (
            f"Не удалось автоустановить `{pip_name}`: pip недоступен. "
            f"Установите вручную: {sys.executable} -m pip install {pip_name}"
        )
    except subprocess.TimeoutExpired:
        return False, (
            f"Автоустановка `{pip_name}` не завершилась за {timeout}с. "
            f"Установите вручную: pip install {pip_name}"
        )
    if proc.returncode == 0:
        importlib.invalidate_caches()
        if has_module(import_name):
            return True, f"`{pip_name}` установлен автоматически"
    detail = (proc.stderr or proc.stdout or "").strip()[-300:]
    return False, (
        f"Не удалось автоустановить `{pip_name}` (pip вернул {proc.returncode}). "
        f"Установите вручную: pip install {pip_name}. {detail}"
    )


# Common document tool dependencies: import_name -> pip_name
DOC_DEPS: dict[str, str] = {
    "pptx": "python-pptx",
    "docx": "python-docx",
    "openpyxl": "openpyxl",
    "pypdf": "pypdf",
}
