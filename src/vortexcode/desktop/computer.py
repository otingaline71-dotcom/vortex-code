"""Computer-use tooling: own virtual mouse, keyboard, screenshots, wallpaper.

Supports:
- screenshots (Wayland portal, GNOME/KDE/X11 tools, PIL ImageGrab fallback);
- mouse move/click/drag/scroll via an owned ``VirtualMouse`` abstraction;
- keyboard text input, single keys and key combinations;
- wallpapers on GNOME via gsettings with a 24-hour TTL settings backup;
- a topmost permission window before every action (one-time or 10-minute grant).

Wayland (GNOME) input uses the standard RemoteDesktop portal, because
xdotool/XTEST cannot control native Wayland windows.  X11 sessions use xdotool.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from vortexcode.desktop.wayland_portal import (
    PortalError,
    RemoteDesktopPortal,
    portal_available,
    portal_screenshot,
)
from vortexcode.security.backup_vault import BackupVault


class ComputerError(RuntimeError):
    """Base error for computer-use operations."""


class PermissionDenied(ComputerError):
    """The user denied a computer-use action."""


class ScreenshotError(ComputerError):
    """No screenshot backend succeeded."""


@dataclass
class PermissionAnswer:
    allowed: bool
    remember_seconds: float = 0.0
    message: str = ""


class PermissionGate:
    """Shows the topmost Tk permission window in a subprocess."""

    def __init__(
        self,
        *,
        timeout: float = 120.0,
        dialog_script: str | Path | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self.dialog_script = Path(dialog_script) if dialog_script else Path(__file__).with_name("permission_dialog.py")
        self._grants: dict[str, float] = {}

    def clear_cache(self) -> None:
        self._grants.clear()

    def _remembered(self, category: str) -> bool:
        expiry = self._grants.get(category)
        if expiry is None:
            return False
        if time.time() >= expiry:
            self._grants.pop(category, None)
            return False
        return True

    def request(self, category: str, title: str, details: str) -> PermissionAnswer:
        if self._remembered(category):
            return PermissionAnswer(True, 0.0, "разрешено ранее (сессия/10 минут)")
        try:
            from vortexcode.security import redact_secrets

            safe_details = redact_secrets(details or "")
        except Exception:
            safe_details = details or ""
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return PermissionAnswer(False, 0.0, "нет графического дисплея для окна разрешения")
        cmd = [
            sys.executable,
            str(self.dialog_script),
            "--title",
            "VortexCode — запрос разрешения",
            "--action",
            title or category,
            "--details",
            safe_details,
            "--timeout",
            str(max(5, int(self.timeout))),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout + 10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return PermissionAnswer(False, 0.0, f"окно разрешения недоступно: {exc}")
        payload: dict[str, Any] = {}
        for line in reversed((proc.stdout or "").splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    payload = parsed
                    break
            except json.JSONDecodeError:
                continue
        allowed = bool(payload.get("allowed"))
        remember = float(payload.get("remember_seconds") or 0.0)
        reason = str(payload.get("reason") or (proc.stderr or "").strip()[:300] or "действие не разрешено")
        if allowed and remember > 0:
            self._grants[category] = time.time() + remember
        return PermissionAnswer(allowed, remember if allowed else 0.0, reason)


# ---------------------------------------------------------------------------
# Input backends
# ---------------------------------------------------------------------------
_BUTTON_NUMBERS = {"left": 1, "middle": 2, "right": 3}


def _validate_key_tokens(combo: str) -> list[str]:
    text = (combo or "").strip()
    if not text:
        raise ComputerError("Пустая комбинация клавиш.")
    tokens = [part.strip() for part in text.split("+") if part.strip()]
    if not tokens or len(tokens) > 8:
        raise ComputerError("Некорректная комбинация клавиш.")
    for token in tokens:
        if not re.fullmatch(r"[A-Za-z0-9_]+", token):
            raise ComputerError(f"Недопустимый токен клавиши: {token!r}")
    return tokens


class _XdotoolBackend:
    name = "xdotool"

    def __init__(self, binary: str, runner: Callable[..., Any]) -> None:
        self.binary = binary
        self._runner = runner

    def _call(self, *args: str, timeout: float = 10.0) -> Any:
        try:
            proc = self._runner(
                [self.binary, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ComputerError(f"xdotool недоступен: {exc}") from exc
        return proc

    def screen_size(self) -> tuple[int, int] | None:
        proc = self._call("getdisplaygeometry", timeout=5.0)
        if getattr(proc, "returncode", 1) != 0:
            return None
        match = re.search(r"(\d+)\s+(\d+)", str(getattr(proc, "stdout", "") or ""))
        if not match:
            return None
        return int(match.group(1)), int(match.group(2))

    def mouse_move(self, x: int, y: int) -> None:
        proc = self._call("mousemove", str(int(x)), str(int(y)))
        if getattr(proc, "returncode", 1) != 0:
            raise ComputerError(
                (str(getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "")).strip()
                or "xdotool mousemove завершился ошибкой"
            )

    def button(self, button: str, pressed: bool) -> None:
        number = _BUTTON_NUMBERS.get(button.lower(), 1)
        proc = self._call("mousedown" if pressed else "mouseup", str(number))
        if getattr(proc, "returncode", 1) != 0:
            raise ComputerError("xdotool не смог нажать кнопку мыши")

    def scroll(self, direction: str, amount: int) -> None:
        button_no = "4" if direction.lower() == "up" else "5"
        proc = self._call("click", "--repeat", str(max(1, int(amount))), "--delay", "30", button_no)
        if getattr(proc, "returncode", 1) != 0:
            raise ComputerError("xdotool не смог прокрутить колесо мыши")

    def type_text(self, text: str) -> None:
        proc = self._call("type", "--clearmodifiers", "--delay", "12", "--", text, timeout=60.0)
        if getattr(proc, "returncode", 1) != 0:
            proc = self._call("type", "--clearmodifiers", "--delay", "12", text, timeout=60.0)
        if getattr(proc, "returncode", 1) != 0:
            raise ComputerError("xdotool не смог ввести текст")

    def key_combo(self, tokens: list[str]) -> None:
        proc = self._call("key", "--clearmodifiers", "+".join(tokens))
        if getattr(proc, "returncode", 1) != 0:
            raise ComputerError("xdotool не смог нажать клавиши")

    def position(self) -> tuple[int, int] | None:
        proc = self._call("getmouselocation", "--shell", timeout=5.0)
        if getattr(proc, "returncode", 1) != 0:
            return None
        values: dict[str, str] = {}
        for line in str(getattr(proc, "stdout", "") or "").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
        try:
            return int(values["X"]), int(values["Y"])
        except (KeyError, ValueError):
            return None

    def close(self) -> None:
        return None


class _WaylandInputBackend:
    name = "wayland-portal"

    def __init__(self, timeout: float = 180.0) -> None:
        self._portal = RemoteDesktopPortal(timeout=timeout)

    def screen_size(self) -> tuple[int, int] | None:
        return self._portal.screen_size()

    def mouse_move(self, x: int, y: int) -> None:
        self._portal.mouse_move(x, y)

    def button(self, button: str, pressed: bool) -> None:
        self._portal.button(button, pressed)

    def scroll(self, direction: str, amount: int) -> None:
        self._portal.scroll(direction, amount)

    def type_text(self, text: str) -> None:
        self._portal.type_text(text)

    def key_combo(self, tokens: list[str]) -> None:
        self._portal.key_combo(tokens)

    def position(self) -> tuple[int, int] | None:
        return None

    def close(self) -> None:
        self._portal.close()


class VirtualMouse:
    """Own virtual mouse controller; tracks its position and drives a backend."""

    def __init__(self, computer: "ComputerUse") -> None:
        self._computer = computer

    @property
    def position(self) -> tuple[int, int]:
        return self._computer.get_mouse_position()

    def move(self, x: int, y: int) -> str:
        return self._computer.mouse_move(x, y)

    def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> str:
        return self._computer.mouse_click(x, y, button=button)

    def double_click(self, x: int | None = None, y: int | None = None) -> str:
        return self._computer.mouse_double_click(x, y)

    def right_click(self, x: int | None = None, y: int | None = None) -> str:
        return self._computer.mouse_right_click(x, y)

    def drag(self, x1: int, y1: int, x2: int, y2: int, button: str = "left") -> str:
        return self._computer.mouse_drag(x1, y1, x2, y2, button=button)

    def scroll(self, direction: str = "down", amount: int = 3) -> str:
        return self._computer.mouse_scroll(direction, amount)


# ---------------------------------------------------------------------------
# ComputerUse service
# ---------------------------------------------------------------------------
_WALLPAPER_KEYS = (
    ("org.gnome.desktop.background", "picture-uri"),
    ("org.gnome.desktop.background", "picture-uri-dark"),
)
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}


def _gvariant_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


class ComputerUse:
    def __init__(
        self,
        *,
        workspace_dir: str | Path,
        desktop_dir: str | Path | None = None,
        vault: BackupVault | None = None,
        gate: PermissionGate | None = None,
        runner: Callable[..., Any] | None = None,
        screenshot_backend: Callable[[Path], str] | None = None,
        input_backend: Any | None = None,
        gsettings_binary: str | None = None,
        xdotool_binary: str | None = None,
        screenshots_dir: str | Path | None = None,
        screen_size: tuple[int, int] | None = None,
        backup_ttl_seconds: float = 24 * 60 * 60,
        auto_cleanup_backups: bool = True,
        backup_cleanup_interval: float = 300.0,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.desktop_dir = (
            Path(desktop_dir).expanduser().resolve()
            if desktop_dir is not None
            else self._default_desktop_dir()
        )
        self.memory_dir = self.workspace_dir / ".vortex_memory"
        self.vault = vault or BackupVault(
            self.memory_dir / "backups",
            ttl_seconds=backup_ttl_seconds,
            auto_cleanup=auto_cleanup_backups,
            cleanup_interval=backup_cleanup_interval,
            external_cleanup=auto_cleanup_backups,
        )
        self.gate = gate or PermissionGate()
        self._runner = runner or subprocess.run
        self._screenshot_backend = screenshot_backend
        self._given_input_backend = input_backend
        self._input_backend: Any | None = input_backend
        self._gsettings_binary = gsettings_binary if gsettings_binary is not None else shutil.which("gsettings")
        self._xdotool_binary = xdotool_binary if xdotool_binary is not None else shutil.which("xdotool")
        self.screenshots_dir = (
            Path(screenshots_dir).expanduser().resolve()
            if screenshots_dir is not None
            else (self.desktop_dir / "VortexScreenshots")
        )
        self._screen_size_override = screen_size
        self._mouse_pos: tuple[int, int] | None = None
        self._last_screenshot: Path | None = None
        self._closed = False
        self.mouse = VirtualMouse(self)

    @staticmethod
    def _default_desktop_dir() -> Path:
        for name in ("Рабочий стол", "Desktop"):
            candidate = Path.home() / name
            if candidate.is_dir():
                return candidate.resolve()
        return (Path.home() / "Desktop").resolve()

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._input_backend is not None and hasattr(self._input_backend, "close"):
                self._input_backend.close()
        except Exception:
            pass
        try:
            self.vault.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ capabilities
    def _session_type(self) -> str:
        return (os.environ.get("XDG_SESSION_TYPE") or "").strip().lower()

    def _is_wayland_session(self) -> bool:
        return self._session_type() == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))

    def _planned_input_backend_name(self) -> str:
        if self._given_input_backend is not None:
            return str(getattr(self._given_input_backend, "name", "injected"))
        if self._is_wayland_session() and portal_available():
            return "wayland-portal"
        if self._xdotool_binary:
            return "xdotool"
        return "none"

    def _planned_screenshot_backends(self) -> list[str]:
        if self._screenshot_backend is not None:
            return ["injected"]
        names: list[str] = []
        for tool in ("grim", "gnome-screenshot", "spectacle", "scrot", "maim"):
            if shutil.which(tool):
                names.append(tool)
        if self._is_wayland_session() and portal_available():
            names.append("wayland-portal")
        try:
            import PIL.ImageGrab  # noqa: F401

            names.append("PIL.ImageGrab")
        except Exception:
            pass
        return names or ["none"]

    def capabilities(self) -> dict[str, Any]:
        return {
            "session": self._session_type() or "unknown",
            "display": bool(os.environ.get("DISPLAY")),
            "wayland": self._is_wayland_session(),
            "gui": bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")),
            "input_backend": self._planned_input_backend_name(),
            "screenshot_backends": self._planned_screenshot_backends(),
            "gsettings": self._gsettings_binary or None,
            "virtual_mouse": True,
            "permission_window": True,
            "backup_ttl_hours": round(self.vault.ttl_seconds / 3600.0, 2),
            "backup_dir": str(self.vault.root),
            "screenshots_dir": str(self.screenshots_dir),
            "backups": [record.summary() for record in self.vault.list()],
        }

    # ------------------------------------------------------------------ permissions
    def _require_permission(self, category: str, title: str, details: str = "") -> None:
        try:
            from vortexcode.security.permissions import get_profile

            if get_profile() == "readonly":
                raise PermissionDenied("Профиль READONLY запрещает управление компьютером.")
        except PermissionDenied:
            raise
        except Exception:
            pass
        answer = self.gate.request(category, title, details)
        if isinstance(answer, PermissionAnswer):
            allowed = answer.allowed
            message = answer.message
        elif hasattr(answer, "allowed"):
            allowed = bool(getattr(answer, "allowed"))
            message = str(getattr(answer, "message", "") or "")
        else:
            allowed = bool(answer)
            message = ""
        if not allowed:
            raise PermissionDenied(message or "Пользователь отклонил действие.")

    # ------------------------------------------------------------------ helpers
    def _run(
        self,
        argv: list[str],
        *,
        timeout: float = 15.0,
        check: bool = False,
    ) -> Any:
        try:
            proc = self._runner(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise ComputerError(f"Команда не найдена: {argv[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ComputerError(f"Таймаут команды: {' '.join(argv[:3])}") from exc
        except OSError as exc:
            raise ComputerError(f"Не удалось выполнить {argv[0]}: {exc}") from exc
        if check and getattr(proc, "returncode", 1) != 0:
            detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()[:300]
            raise ComputerError(f"Команда завершилась с ошибкой ({getattr(proc, 'returncode', '?')}): {detail}")
        return proc

    def _get_backend(self) -> Any:
        if self._input_backend is not None:
            return self._input_backend
        if self._is_wayland_session() and portal_available():
            self._input_backend = _WaylandInputBackend(timeout=180.0)
            return self._input_backend
        if self._xdotool_binary:
            self._input_backend = _XdotoolBackend(self._xdotool_binary, self._runner)
            return self._input_backend
        raise ComputerError(
            "Нет backend управления вводом: на Wayland нужен xdg-desktop-portal RemoteDesktop, "
            "на X11 — xdotool."
        )

    def screen_size(self) -> tuple[int, int]:
        if self._screen_size_override is not None:
            return (int(self._screen_size_override[0]), int(self._screen_size_override[1]))
        if self._xdotool_binary:
            proc = self._run([self._xdotool_binary, "getdisplaygeometry"], timeout=5.0)
            if getattr(proc, "returncode", 1) == 0:
                match = re.search(r"(\d+)\s+(\d+)", str(getattr(proc, "stdout", "") or ""))
                if match:
                    return int(match.group(1)), int(match.group(2))
        if shutil.which("xrandr"):
            proc = self._run(["xrandr", "--current"], timeout=8.0)
            match = re.search(r"current\s+(\d+)\s*x\s*(\d+)", str(getattr(proc, "stdout", "") or ""))
            if match:
                return int(match.group(1)), int(match.group(2))
        raise ComputerError("Не удалось определить размер экрана.")

    def _validate_coordinates(self, x: Any, y: Any) -> tuple[int, int]:
        try:
            xi, yi = int(x), int(y)
        except (TypeError, ValueError) as exc:
            raise ComputerError("Координаты должны быть целыми числами.") from exc
        if xi < 0 or yi < 0:
            raise ComputerError("Координаты не могут быть отрицательными.")
        try:
            width, height = self.screen_size()
        except ComputerError:
            width = height = 0
        if width and height and (xi >= width or yi >= height):
            raise ComputerError(f"Координаты ({xi}, {yi}) вне экрана {width}x{height}.")
        return xi, yi

    def _backend_label(self, backend: Any) -> str:
        return str(getattr(backend, "name", backend.__class__.__name__))

    # ------------------------------------------------------------------ virtual mouse
    def get_mouse_position(self) -> tuple[int, int]:
        if self._input_backend is not None:
            try:
                pos = self._input_backend.position()
                if pos is not None:
                    self._mouse_pos = pos
                    return pos
            except Exception:
                pass
        if self._mouse_pos is not None:
            return self._mouse_pos
        if self._xdotool_binary and not self._is_wayland_session():
            try:
                proc = self._run([self._xdotool_binary, "getmouselocation", "--shell"], timeout=5.0)
                if getattr(proc, "returncode", 1) == 0:
                    values = dict(
                        line.split("=", 1)
                        for line in str(getattr(proc, "stdout", "") or "").splitlines()
                        if "=" in line
                    )
                    pos = (int(values.get("X", "0")), int(values.get("Y", "0")))
                    self._mouse_pos = pos
                    return pos
            except Exception:
                pass
        try:
            width, height = self.screen_size()
            self._mouse_pos = (width // 2, height // 2)
        except ComputerError:
            self._mouse_pos = (0, 0)
        return self._mouse_pos

    def mouse_move(self, x: int, y: int) -> str:
        xi, yi = self._validate_coordinates(x, y)
        self._require_permission("mouse", "Переместить курсор мыши", f"move -> ({xi}, {yi})")
        backend = self._get_backend()
        try:
            backend.mouse_move(xi, yi)
        except (PortalError, ComputerError) as exc:
            raise ComputerError(str(exc)) from exc
        self._mouse_pos = (xi, yi)
        return f"Курсор перемещён в ({xi}, {yi}) · backend={self._backend_label(backend)}"

    def mouse_click(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
        count: int = 1,
    ) -> str:
        button_name = (button or "left").strip().lower()
        if button_name not in _BUTTON_NUMBERS:
            raise ComputerError("Кнопка мыши должна быть left, middle или right.")
        count_int = max(1, min(int(count), 5))
        if x is not None or y is not None:
            if x is None or y is None:
                raise ComputerError("Укажите обе координаты x и y.")
            xi, yi = self._validate_coordinates(x, y)
            target_text = f"({xi}, {yi})"
        else:
            xi, yi = self.get_mouse_position()
            target_text = f"текущая позиция ({xi}, {yi})"
        self._require_permission(
            "mouse",
            "Клик мышью",
            f"click {button_name} ×{count_int} -> {target_text}",
        )
        backend = self._get_backend()
        try:
            backend.mouse_move(xi, yi)
            for index in range(count_int):
                backend.button(button_name, True)
                time.sleep(0.03)
                backend.button(button_name, False)
                if index + 1 < count_int:
                    time.sleep(0.09)
        except (PortalError, ComputerError) as exc:
            raise ComputerError(str(exc)) from exc
        self._mouse_pos = (xi, yi)
        return (
            f"Клик: {button_name} ×{count_int} в ({xi}, {yi}) · "
            f"backend={self._backend_label(backend)}"
        )

    def mouse_double_click(self, x: int | None = None, y: int | None = None) -> str:
        return self.mouse_click(x, y, button="left", count=2)

    def mouse_right_click(self, x: int | None = None, y: int | None = None) -> str:
        return self.mouse_click(x, y, button="right", count=1)

    def mouse_drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        button: str = "left",
    ) -> str:
        start = self._validate_coordinates(x1, y1)
        end = self._validate_coordinates(x2, y2)
        button_name = (button or "left").strip().lower()
        if button_name not in _BUTTON_NUMBERS:
            raise ComputerError("Кнопка мыши должна быть left, middle или right.")
        self._require_permission(
            "mouse",
            "Перетаскивание мышью",
            f"drag {button_name}: ({start[0]}, {start[1]}) -> ({end[0]}, {end[1]})",
        )
        backend = self._get_backend()
        try:
            backend.mouse_move(*start)
            backend.button(button_name, True)
            steps = 8
            for step in range(1, steps + 1):
                fx = start[0] + (end[0] - start[0]) * step / steps
                fy = start[1] + (end[1] - start[1]) * step / steps
                backend.mouse_move(round(fx), round(fy))
                time.sleep(0.02)
            backend.button(button_name, False)
        except (PortalError, ComputerError) as exc:
            try:
                backend.button(button_name, False)
            except Exception:
                pass
            raise ComputerError(str(exc)) from exc
        self._mouse_pos = end
        return (
            f"Перетаскивание: ({start[0]}, {start[1]}) -> ({end[0]}, {end[1]}) "
            f"кнопкой {button_name} · backend={self._backend_label(backend)}"
        )

    def mouse_scroll(self, direction: str = "down", amount: int = 3) -> str:
        dir_clean = (direction or "down").strip().lower()
        if dir_clean in ("up", "вверх", "wheelup"):
            dir_clean = "up"
        elif dir_clean in ("down", "вниз", "wheeldown"):
            dir_clean = "down"
        else:
            raise ComputerError("Направление прокрутки: up или down.")
        count = max(1, min(int(amount), 50))
        self._require_permission("mouse", "Прокрутка колеса мыши", f"scroll {dir_clean} ×{count}")
        backend = self._get_backend()
        try:
            backend.scroll(dir_clean, count)
        except (PortalError, ComputerError) as exc:
            raise ComputerError(str(exc)) from exc
        return f"Прокрутка: {dir_clean} ×{count} · backend={self._backend_label(backend)}"

    # ------------------------------------------------------------------ keyboard
    def type_text(self, text: str) -> str:
        if text is None or text == "":
            raise ComputerError("Текст для ввода пуст.")
        self._require_permission("keyboard", "Ввод текста с клавиатуры", f"type_text: {text[:260]!r}")
        backend = self._get_backend()
        try:
            backend.type_text(text)
        except (PortalError, ComputerError) as exc:
            raise ComputerError(str(exc)) from exc
        return f"Введён текст ({len(text)} симв.) · backend={self._backend_label(backend)}"

    def press_key(self, key: str) -> str:
        tokens = _validate_key_tokens(key)
        self._require_permission("keyboard", "Нажатие клавиш", f"key: {'+'.join(tokens)}")
        backend = self._get_backend()
        try:
            backend.key_combo(tokens)
        except (PortalError, ComputerError) as exc:
            raise ComputerError(str(exc)) from exc
        return f"Нажато: {'+'.join(tokens)} · backend={self._backend_label(backend)}"

    def hotkey(self, combo: str) -> str:
        tokens = _validate_key_tokens(combo)
        self._require_permission("keyboard", "Горячие клавиши", f"hotkey: {'+'.join(tokens)}")
        backend = self._get_backend()
        try:
            backend.key_combo(tokens)
        except (PortalError, ComputerError) as exc:
            raise ComputerError(str(exc)) from exc
        return f"Комбинация: {'+'.join(tokens)} · backend={self._backend_label(backend)}"

    # ------------------------------------------------------------------ screenshots
    def _verify_image(self, path: Path) -> tuple[int, int]:
        if not path.is_file() or path.stat().st_size <= 0:
            raise ScreenshotError(f"Скриншот не создан: {path}")
        try:
            from PIL import Image

            with Image.open(path) as image:
                width, height = image.size
                image.verify()
            return int(width), int(height)
        except Exception as exc:
            raise ScreenshotError(f"Файл не является корректным изображением: {path} ({exc})") from exc

    def _capture_screenshot(self, target: Path) -> str:
        if self._screenshot_backend is not None:
            backend_name = self._screenshot_backend(target)
            self._verify_image(target)
            return str(getattr(backend_name, "name", backend_name))

        errors: list[str] = []
        target.parent.mkdir(parents=True, exist_ok=True)

        def try_command(name: str, argv: list[str], timeout: float = 20.0) -> str | None:
            try:
                proc = self._run(argv, timeout=timeout)
                if getattr(proc, "returncode", 1) == 0 and target.is_file() and target.stat().st_size > 0:
                    self._verify_image(target)
                    return name
                errors.append(
                    f"{name}: rc={getattr(proc, 'returncode', '?')} "
                    f"{(getattr(proc, 'stderr', '') or '').strip()[:160]}"
                )
            except Exception as exc:
                errors.append(f"{name}: {exc}")
            return None

        wayland = self._is_wayland_session()

        if wayland and shutil.which("grim"):
            done = try_command("grim", ["grim", str(target)])
            if done:
                return done
        if shutil.which("gnome-screenshot"):
            done = try_command("gnome-screenshot", ["gnome-screenshot", "-f", str(target)])
            if done:
                return done
        if shutil.which("spectacle"):
            done = try_command("spectacle", ["spectacle", "-b", "-n", "-o", str(target)])
            if done:
                return done
        if shutil.which("scrot"):
            done = try_command("scrot", ["scrot", "-o", str(target)])
            if done:
                return done
        if shutil.which("maim"):
            done = try_command("maim", ["maim", str(target)])
            if done:
                return done

        if wayland and portal_available():
            try:
                backend = portal_screenshot(target, timeout=90.0)
                self._verify_image(target)
                return backend
            except Exception as exc:
                errors.append(f"wayland-portal: {exc}")

        if not wayland and self._xdotool_binary:
            # ImageMagick import is unreliable under some builds; try anyway as last X11 tool.
            if shutil.which("import"):
                done = try_command("import", ["import", "-window", "root", str(target)])
                if done:
                    return done

        try:
            from PIL import ImageGrab

            image = ImageGrab.grab()
            image.save(target)
            self._verify_image(target)
            return "PIL.ImageGrab"
        except Exception as exc:
            errors.append(f"PIL.ImageGrab: {exc}")

        detail = "; ".join(errors[:5]) or "нет доступных backend'ов"
        raise ScreenshotError(f"Не удалось сделать скриншот: {detail}")

    def screenshot(self, path: str | Path | None = None) -> dict[str, Any]:
        if path:
            target = Path(path).expanduser()
            if not target.is_absolute():
                target = self.desktop_dir / target
            target = target.resolve()
        else:
            timestamp = time.strftime("%Y%m%d-%H%M%S")
            target = self.screenshots_dir / f"screenshot_{timestamp}_{uuid.uuid4().hex[:4]}.png"
        if target.suffix.lower() not in _IMAGE_SUFFIXES:
            target = target.with_suffix(".png")
        self._require_permission(
            "screenshot",
            "Сделать скриншот экрана",
            f"screenshot -> {target}",
        )
        backend_name = self._capture_screenshot(target)
        width, height = self._verify_image(target)
        self._last_screenshot = target
        return {
            "path": str(target),
            "width": width,
            "height": height,
            "bytes": target.stat().st_size,
            "backend": backend_name,
        }

    # ------------------------------------------------------------------ wallpaper + backup
    def _require_gsettings(self) -> str:
        if not self._gsettings_binary:
            raise ComputerError("gsettings не найден: управление обоями GNOME недоступно.")
        return self._gsettings_binary

    def _gsettings_get(self, schema: str, key: str) -> str | None:
        binary = self._require_gsettings()
        proc = self._run([binary, "get", schema, key], timeout=8.0)
        if getattr(proc, "returncode", 1) != 0:
            return None
        value = str(getattr(proc, "stdout", "") or "").strip()
        return value or None

    def _gsettings_set(self, schema: str, key: str, value: str) -> None:
        binary = self._require_gsettings()
        proc = self._run([binary, "set", schema, key, value], timeout=8.0)
        if getattr(proc, "returncode", 1) != 0:
            detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()[:240]
            raise ComputerError(f"gsettings set {schema} {key} не выполнен: {detail}")

    def wallpaper_status(self) -> dict[str, Any]:
        current: dict[str, str] = {}
        for schema, key in _WALLPAPER_KEYS:
            try:
                value = self._gsettings_get(schema, key)
            except ComputerError:
                value = None
            if value is not None:
                current[f"{schema}|{key}"] = value
        return {
            "settings": current,
            "backups": [record.summary() for record in self.vault.list()],
        }

    def _resolve_wallpaper_path(self, image_path: str | Path) -> Path:
        raw = Path(str(image_path).strip().strip("\"'<>")).expanduser()
        candidates = [raw] if raw.is_absolute() else [self.workspace_dir / raw, self.desktop_dir / raw, Path.cwd() / raw]
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_file():
                return resolved
        raise ComputerError(f"Файл обоев не найден: {image_path}")

    def _validate_wallpaper_image(self, path: Path) -> None:
        if path.suffix.lower() not in _IMAGE_SUFFIXES:
            raise ComputerError(f"Неподдерживаемый формат изображения: {path.suffix or 'без расширения'}")
        try:
            from PIL import Image

            with Image.open(path) as image:
                image.verify()
        except Exception as exc:
            raise ComputerError(f"Файл обоев не является корректным изображением: {exc}") from exc

    def set_wallpaper(self, image_path: str | Path) -> dict[str, Any]:
        target = self._resolve_wallpaper_path(image_path)
        self._validate_wallpaper_image(target)
        self._require_permission(
            "wallpaper",
            "Изменить обои рабочего стола",
            f"установить обои: {target}\nБудет создан бэкап настроек на 24 часа.",
        )
        current: dict[str, str] = {}
        for schema, key in _WALLPAPER_KEYS:
            value = self._gsettings_get(schema, key)
            if value is not None:
                current[f"{schema}|{key}"] = value
        if not current:
            raise ComputerError("Не удалось прочитать текущие настройки обоев GNOME (gsettings).")
        backup = self.vault.create(
            "wallpaper-settings",
            data={"kind": "gnome-gsettings", "settings": current, "image": str(target)},
        )
        uri = target.as_uri()
        quoted = _gvariant_string(uri)
        changed: list[str] = []
        try:
            for schema, key in _WALLPAPER_KEYS:
                if f"{schema}|{key}" not in current:
                    continue
                self._gsettings_set(schema, key, quoted)
                changed.append(f"{schema}|{key}")
        except Exception:
            for flat_key, raw_value in current.items():
                schema, key = flat_key.split("|", 1)
                try:
                    self._gsettings_set(schema, key, raw_value)
                except Exception:
                    pass
            raise
        return {
            "image": str(target),
            "uri": uri,
            "changed": changed,
            "backup_id": backup.id,
            "expires_at": backup.summary()["expires_at"],
            "ttl_hours": 24.0,
        }

    def restore_wallpaper(self, backup_id: str) -> dict[str, Any]:
        self._require_permission(
            "wallpaper",
            "Восстановить обои из бэкапа",
            f"restore wallpaper backup {backup_id}",
        )
        record = self.vault.get(backup_id)
        if record is None:
            raise ComputerError(f"Бэкап `{backup_id}` не найден или уже истёк (24 часа).")
        if record.data.get("kind") != "gnome-gsettings":
            raise ComputerError("Этот бэкап не является бэкапом настроек обоев.")
        settings = record.data.get("settings") or {}
        if not isinstance(settings, dict) or not settings:
            raise ComputerError("В бэкапе нет настроек обоев.")
        for flat_key, raw_value in settings.items():
            if "|" not in str(flat_key):
                continue
            schema, key = str(flat_key).split("|", 1)
            self._gsettings_set(schema, key, str(raw_value))
        self.vault.mark_used(record.id)
        return {
            "restored": list(settings.keys()),
            "backup_id": record.id,
            "consumed": True,
        }

    def list_backups(self) -> list[dict[str, Any]]:
        return [record.summary() for record in self.vault.list()]

    def cleanup_backups(self) -> list[str]:
        return self.vault.cleanup_expired()
