"""Native desktop integration: OS file pickers, opening files, browser.

Uses the most reliable mechanism on Fedora/Wayland first (``zenity``), then
``tkinter`` as a fallback, then a clear no-GUI message. Never fakes a dialog.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable


def gui_available() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _zenity() -> str | None:
    return shutil.which("zenity")


def pick_files(
    title: str = "Выберите файлы",
    *,
    multiple: bool = True,
    file_filter: str | None = None,
) -> list[str]:
    """Open a native open-file dialog. Returns selected absolute paths (may be empty)."""
    if not gui_available():
        return []

    zen = _zenity()
    if zen:
        cmd = [zen, "--file-selection", f"--title={title}"]
        if multiple:
            cmd += ["--multiple", "--separator=\n"]
        if file_filter:
            cmd.append(f"--file-filter={file_filter}")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired):
            proc = None
        if proc is not None and proc.returncode == 0:
            return [p.strip() for p in proc.stdout.splitlines() if p.strip()]
        if proc is not None and proc.returncode not in (0, 1):
            # zenity error -> try tkinter fallback
            pass
        elif proc is not None and proc.returncode == 1:
            return []  # user cancelled

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            if multiple:
                selected = filedialog.askopenfilenames(title=title)
                return list(selected)
            single = filedialog.askopenfilename(title=title)
            return [single] if single else []
        finally:
            root.destroy()
    except Exception:
        return []


def pick_directory(title: str = "Выберите папку") -> str | None:
    """Open a native folder dialog. Returns absolute path or None."""
    if not gui_available():
        return None

    zen = _zenity()
    if zen:
        try:
            proc = subprocess.run(
                [zen, "--file-selection", "--directory", f"--title={title}"],
                capture_output=True,
                text=True,
                timeout=600,
            )
        except (OSError, subprocess.TimeoutExpired):
            proc = None
        if proc is not None and proc.returncode == 0:
            out = proc.stdout.strip()
            return out or None
        if proc is not None:
            return None

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            folder = filedialog.askdirectory(title=title)
            return folder or None
        finally:
            root.destroy()
    except Exception:
        return None


def open_with_default(path: str | Path) -> bool:
    """Open a file with the OS default application."""
    p = Path(path)
    if not p.exists():
        return False
    opener = "xdg-open" if shutil.which("xdg-open") else ("open" if shutil.which("open") else None)
    if not opener:
        return False
    try:
        subprocess.Popen(
            [opener, str(p)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def set_clipboard_text(text: str) -> bool:
    """Put text into the system clipboard using Wayland/X11/macOS/Windows tools."""
    if not text:
        return False
    commands: list[list[str]] = []
    if sys.platform == "darwin" and shutil.which("pbcopy"):
        commands.append(["pbcopy"])
    if os.name == "nt" and shutil.which("clip"):
        commands.append(["clip"])
    if shutil.which("wl-copy"):
        if os.environ.get("WAYLAND_DISPLAY"):
            commands.insert(0, ["wl-copy"])
        else:
            commands.append(["wl-copy"])
    if shutil.which("xclip"):
        commands.append(["xclip", "-selection", "clipboard"])
    if shutil.which("xsel"):
        commands.append(["xsel", "--clipboard", "--input"])
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                input=text,
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            if proc.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    try:
        import tkinter as tk

        root = tk.Tk()
        try:
            root.withdraw()
            root.clipboard_clear()
            root.clipboard_append(text)
            root.update()
            return True
        finally:
            root.destroy()
    except Exception:
        return False


def open_in_browser(url: str) -> bool:
    """Open a URL in the user's real browser."""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return _xdg_url(url)


def _xdg_url(url: str) -> bool:
    opener = "xdg-open" if shutil.which("xdg-open") else ("open" if shutil.which("open") else None)
    if not opener:
        return False
    try:
        subprocess.Popen(
            [opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return True
    except OSError:
        return False


def describe_capabilities() -> dict[str, bool]:
    return {
        "gui": gui_available(),
        "zenity": bool(_zenity()),
        "tkinter": _has_tkinter(),
        "xdg_open": bool(shutil.which("xdg-open")),
    }


def _has_tkinter() -> bool:
    try:
        import tkinter  # noqa: F401

        return True
    except Exception:
        return False
