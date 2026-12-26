"""Wayland desktop portal helpers: screenshots and RemoteDesktop input.

Used on GNOME/Wayland where XTEST/xdotool cannot control native windows.
Both features rely on the standard xdg-desktop-portal interfaces and therefore
show the system consent dialog on first use (the user's approval is required).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable


class PortalError(RuntimeError):
    """Raised when xdg-desktop-portal is unavailable or denies a request."""


def _deep_unwrap(value: Any) -> Any:
    if hasattr(value, "unpack"):
        try:
            value = value.unpack()
        except Exception:
            pass
    if isinstance(value, dict):
        return {key: _deep_unwrap(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return tuple(_deep_unwrap(item) for item in value)
    return value


_GI_PYTHON_CHECKED = False
_GI_PYTHON: str | None = None
_CURRENT_GI_CHECKED = False
_CURRENT_GI = False


def _has_current_gi() -> bool:
    global _CURRENT_GI, _CURRENT_GI_CHECKED
    if _CURRENT_GI_CHECKED:
        return _CURRENT_GI
    _CURRENT_GI_CHECKED = True
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib  # noqa: F401

        _CURRENT_GI = True
    except Exception:
        _CURRENT_GI = False
    return _CURRENT_GI


def _interpreter_has_gi(executable: str) -> bool:
    try:
        proc = subprocess.run(
            [
                executable,
                "-c",
                "import gi; gi.require_version('Gio','2.0'); from gi.repository import Gio, GLib",
            ],
            capture_output=True,
            text=True,
            timeout=6,
        )
        return proc.returncode == 0
    except Exception:
        return False


def system_gi_python() -> str | None:
    """Return an interpreter with PyGObject (system python inside a venv)."""
    global _GI_PYTHON, _GI_PYTHON_CHECKED
    if _GI_PYTHON_CHECKED:
        return _GI_PYTHON
    _GI_PYTHON_CHECKED = True
    if _has_current_gi():
        _GI_PYTHON = sys.executable
        return _GI_PYTHON
    candidates: list[str] = []
    explicit = (os.environ.get("VORTEX_SYSTEM_PYTHON") or "").strip()
    if explicit:
        candidates.append(explicit)
    candidates.extend(["/usr/bin/python3", "/usr/local/bin/python3"])
    base_prefix = getattr(sys, "base_prefix", "")
    if base_prefix:
        candidates.append(str(Path(base_prefix) / "bin" / "python3"))
    which_python = shutil.which("python3")
    if which_python:
        candidates.append(which_python)
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen or not Path(candidate).exists():
            continue
        seen.add(candidate)
        if _interpreter_has_gi(candidate):
            _GI_PYTHON = candidate
            return _GI_PYTHON
    _GI_PYTHON = None
    return None


def portal_available() -> bool:
    return bool(_has_current_gi() or system_gi_python())


class _PortalClient:
    def __init__(self, timeout: float = 120.0) -> None:
        self.timeout = float(timeout)
        self.bus: Any = None
        self.Gio: Any = None
        self.GLib: Any = None
        self.sender = ""
        self._init_done = False

    def ensure(self) -> None:
        if self._init_done:
            return
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception as exc:
            raise PortalError(f"Gio/GLib недоступны: {exc}") from exc
        try:
            self.Gio = Gio
            self.GLib = GLib
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            if self.bus is None:
                raise PortalError("Нет соединения с D-Bus session bus.")
            self.sender = str(self.bus.get_unique_name() or "").lstrip(":").replace(".", "_")
            self._init_done = True
        except PortalError:
            raise
        except Exception as exc:
            raise PortalError(f"Не удалось подключиться к D-Bus: {exc}") from exc

    def request(
        self,
        interface: str,
        method: str,
        build_parameters: Callable[[str], Any],
        *,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        self.ensure()
        Gio, GLib = self.Gio, self.GLib
        wait_seconds = float(timeout if timeout is not None else self.timeout)
        token = "vortex_" + uuid.uuid4().hex
        request_path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        state: dict[str, Any] = {}
        loop = GLib.MainLoop()

        def on_response(
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            _signal: str,
            params: Any,
            _user_data: Any,
        ) -> None:
            try:
                code, results = params.unpack()
                state["code"] = int(code)
                state["results"] = _deep_unwrap(results) if isinstance(results, dict) else {}
            except Exception as exc:
                state["error"] = str(exc)
            finally:
                try:
                    loop.quit()
                except Exception:
                    pass

        subscription = self.bus.signal_subscribe(
            "org.freedesktop.portal.Desktop",
            "org.freedesktop.portal.Request",
            "Response",
            request_path,
            None,
            Gio.DBusSignalFlags.NONE,
            on_response,
            None,
        )
        timeout_id = None
        try:
            params = build_parameters(token)
            result = self.bus.call_sync(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                interface,
                method,
                params,
                GLib.VariantType.new("(o)"),
                Gio.DBusCallFlags.NONE,
                10_000,
                None,
            )
            handle = str(result.unpack()[0])
            if handle and handle != request_path:
                try:
                    self.bus.signal_unsubscribe(subscription)
                except Exception:
                    pass
                request_path = handle
                subscription = self.bus.signal_subscribe(
                    "org.freedesktop.portal.Desktop",
                    "org.freedesktop.portal.Request",
                    "Response",
                    request_path,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    on_response,
                    None,
                )

            def on_timeout() -> bool:
                state["timeout"] = True
                try:
                    loop.quit()
                except Exception:
                    pass
                return False

            timeout_id = GLib.timeout_add(max(1000, int(wait_seconds * 1000)), on_timeout)
            if "code" not in state:
                loop.run()
        except PortalError:
            raise
        except Exception as exc:
            raise PortalError(f"Ошибка вызова Wayland-портала {interface}.{method}: {exc}") from exc
        finally:
            if timeout_id is not None:
                try:
                    GLib.source_remove(timeout_id)
                except Exception:
                    pass
            try:
                self.bus.signal_unsubscribe(subscription)
            except Exception:
                pass

        if state.get("timeout"):
            raise PortalError("Таймаут ожидания ответа Wayland-портала (разрешение не выдано).")
        if "error" in state:
            raise PortalError(f"Ошибка ответа портала: {state['error']}")
        if "code" not in state:
            raise PortalError("Wayland-портал не прислал ответ.")
        return int(state["code"]), dict(state.get("results") or {})


def _portal_screenshot_direct(target: Path | str, *, timeout: float = 120.0) -> str:
    """Capture the screen through xdg-desktop-portal in a process with PyGObject."""
    client = _PortalClient(timeout=timeout)
    client.ensure()
    GLib = client.GLib

    def build(token: str) -> Any:
        return GLib.Variant(
            "(sa{sv})",
            (
                "",
                {
                    "handle_token": GLib.Variant("s", token),
                    "modal": GLib.Variant("b", True),
                },
            ),
        )

    code, results = client.request(
        "org.freedesktop.portal.Screenshot", "Screenshot", build, timeout=timeout
    )
    if code != 0:
        raise PortalError(f"Wayland-портал отклонил скриншот (код {code}).")
    uri = results.get("uri")
    if not uri:
        raise PortalError("Wayland-портал не вернул URI скриншота.")
    parsed = urllib.parse.urlparse(str(uri))
    source = Path(urllib.parse.unquote(parsed.path))
    if not source.is_file():
        raise PortalError(f"Портал вернул несуществующий файл: {source}")
    destination = Path(target).expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() != destination:
        try:
            shutil.move(str(source), str(destination))
        except OSError:
            shutil.copy2(source, destination)
    return "wayland-portal"


def _rpc_call(
    python: str,
    payload: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [python, str(Path(__file__).resolve()), "--rpc"],
            input=json.dumps(payload, ensure_ascii=False) + "\n",
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise PortalError("Таймаут ожидания Wayland-портала.") from exc
    except OSError as exc:
        raise PortalError(f"Не удалось запустить системный Python для портала: {exc}") from exc
    response: dict[str, Any] | None = None
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                response = parsed
                break
        except json.JSONDecodeError:
            continue
    if response is None:
        detail = (proc.stderr or proc.stdout or "").strip()[-300:]
        raise PortalError(f"Wayland-портал не вернул ответ (rc={proc.returncode}): {detail}")
    if not response.get("ok"):
        raise PortalError(str(response.get("error") or "Wayland-портал отклонил запрос."))
    return response


def portal_screenshot(target: Path | str, *, timeout: float = 120.0) -> str:
    """Capture the screen via portal, using a system-python helper inside a venv."""
    destination = Path(target).expanduser().resolve()
    if _has_current_gi():
        return _portal_screenshot_direct(destination, timeout=timeout)
    python = system_gi_python()
    if not python:
        raise PortalError("PyGObject (gi) не найден ни в текущем, ни в системном Python.")
    response = _rpc_call(
        python,
        {"op": "screenshot", "target": str(destination), "timeout": timeout},
        timeout=timeout + 15.0,
    )
    return str(response.get("backend") or "wayland-portal")


def _keysym_for_char(char: str) -> int:
    if char == "\n":
        return 0xFF0D
    if char == "\t":
        return 0xFF09
    code = ord(char)
    if 0x20 <= code <= 0x7E:
        return code
    return 0x01000000 | code


_SPECIAL_KEYSYMS: dict[str, int] = {
    "enter": 0xFF0D,
    "return": 0xFF0D,
    "esc": 0xFF1B,
    "escape": 0xFF1B,
    "tab": 0xFF09,
    "space": 0x20,
    "backspace": 0xFF08,
    "delete": 0xFFFF,
    "del": 0xFFFF,
    "insert": 0xFF63,
    "home": 0xFF50,
    "end": 0xFF57,
    "pageup": 0xFF55,
    "page_up": 0xFF55,
    "pagedown": 0xFF56,
    "page_down": 0xFF56,
    "left": 0xFF51,
    "up": 0xFF52,
    "right": 0xFF53,
    "down": 0xFF54,
    "ctrl": 0xFFE3,
    "control": 0xFFE3,
    "shift": 0xFFE1,
    "alt": 0xFFE9,
    "super": 0xFFEB,
    "meta": 0xFFEB,
    "win": 0xFFEB,
}
for _index in range(1, 13):
    _SPECIAL_KEYSYMS[f"f{_index}"] = 0xFFBE + (_index - 1)


def keysym_for_token(token: str) -> int:
    raw = (token or "").strip()
    if not raw:
        return 0
    low = raw.lower()
    if low in _SPECIAL_KEYSYMS:
        return _SPECIAL_KEYSYMS[low]
    if len(raw) == 1:
        return _keysym_for_char(raw)
    return 0


_BUTTON_CODES = {
    "left": 0x110,  # BTN_LEFT
    "right": 0x111,  # BTN_RIGHT
    "middle": 0x112,  # BTN_MIDDLE
}


class RemoteDesktopInput:
    """Wayland input backend using org.freedesktop.portal.RemoteDesktop."""

    def __init__(self, *, timeout: float = 180.0) -> None:
        self.timeout = float(timeout)
        self.client = _PortalClient(timeout=timeout)
        self.session_handle = ""
        self.stream_id = 0
        self.stream_size: tuple[int, int] | None = None
        self._ready = False
        self._closed = False

    def ensure(self) -> None:
        if self._ready:
            return
        self.client.ensure()
        GLib = self.client.GLib

        session_token = "vortex_" + uuid.uuid4().hex

        def build_create(token: str) -> Any:
            return GLib.Variant(
                "(a{sv})",
                (
                    {
                        "handle_token": GLib.Variant("s", token),
                        "session_handle_token": GLib.Variant("s", session_token),
                    },
                ),
            )

        code, results = self.client.request(
            "org.freedesktop.portal.RemoteDesktop",
            "CreateSession",
            build_create,
            timeout=self.timeout,
        )
        if code != 0:
            raise PortalError(f"Wayland не разрешил RemoteDesktop (код {code}).")
        session_handle = results.get("session_handle")
        if not session_handle:
            raise PortalError("Wayland-портал не вернул session_handle.")
        self.session_handle = str(session_handle)

        def build_select(token: str) -> Any:
            return GLib.Variant(
                "(oa{sv})",
                (
                    self.session_handle,
                    {
                        "handle_token": GLib.Variant("s", token),
                        "types": GLib.Variant("u", 3),  # keyboard | pointer
                        "persist_mode": GLib.Variant("u", 1),
                    },
                ),
            )

        code, _results = self.client.request(
            "org.freedesktop.portal.RemoteDesktop",
            "SelectDevices",
            build_select,
            timeout=60.0,
        )
        if code != 0:
            raise PortalError(f"Wayland не разрешил устройства ввода (код {code}).")

        # A monitor stream is required for absolute pointer coordinates.
        def build_sources(token: str) -> Any:
            return GLib.Variant(
                "(oa{sv})",
                (
                    self.session_handle,
                    {
                        "handle_token": GLib.Variant("s", token),
                        "types": GLib.Variant("u", 1),  # MONITOR
                        "multiple": GLib.Variant("b", False),
                    },
                ),
            )

        code, _results = self.client.request(
            "org.freedesktop.portal.ScreenCast",
            "SelectSources",
            build_sources,
            timeout=60.0,
        )
        if code != 0:
            raise PortalError(f"Wayland не разрешил выбор экрана (код {code}).")

        def build_start(token: str) -> Any:
            return GLib.Variant(
                "(osa{sv})",
                (
                    self.session_handle,
                    "",
                    {"handle_token": GLib.Variant("s", token)},
                ),
            )

        code, results = self.client.request(
            "org.freedesktop.portal.RemoteDesktop",
            "Start",
            build_start,
            timeout=self.timeout,
        )
        if code != 0:
            raise PortalError(f"Wayland не запустил RemoteDesktop (код {code}).")
        streams = results.get("streams") or []
        if isinstance(streams, (list, tuple)) and streams:
            first = streams[0]
            if isinstance(first, (list, tuple)) and len(first) >= 2:
                try:
                    self.stream_id = int(first[0])
                except (TypeError, ValueError):
                    self.stream_id = 0
                props = first[1] if isinstance(first[1], dict) else {}
                size = props.get("size") if isinstance(props, dict) else None
                if isinstance(size, (list, tuple)) and len(size) >= 2:
                    try:
                        self.stream_size = (int(size[0]), int(size[1]))
                    except (TypeError, ValueError):
                        self.stream_size = None
        self._ready = True

    def _call(self, method: str, signature: str, values: tuple[Any, ...]) -> None:
        self.ensure()
        Gio, GLib = self.client.Gio, self.client.GLib
        self.client.bus.call_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.RemoteDesktop",
            method,
            GLib.Variant(signature, values),
            None,
            Gio.DBusCallFlags.NONE,
            10_000,
            None,
        )

    def screen_size(self) -> tuple[int, int] | None:
        self.ensure()
        if self.stream_size:
            return self.stream_size
        return None

    def mouse_move(self, x: int, y: int) -> None:
        self._call(
            "NotifyPointerMotionAbsolute",
            "(oa{sv}udd)",
            (self.session_handle, {}, int(self.stream_id), float(x), float(y)),
        )

    def button(self, button: str, pressed: bool) -> None:
        code = _BUTTON_CODES.get(button.lower(), _BUTTON_CODES["left"])
        self._call(
            "NotifyPointerButton",
            "(oa{sv}iu)",
            (self.session_handle, {}, int(code), 1 if pressed else 0),
        )

    def scroll(self, direction: str, amount: int) -> None:
        steps = -abs(int(amount)) if direction.lower() == "up" else abs(int(amount))
        self._call(
            "NotifyPointerAxisDiscrete",
            "(oa{sv}ui)",
            (self.session_handle, {}, 0, int(steps)),
        )

    def keysym(self, keysym: int, pressed: bool) -> None:
        if not keysym:
            return
        self._call(
            "NotifyKeyboardKeysym",
            "(oa{sv}iu)",
            (self.session_handle, {}, int(keysym), 1 if pressed else 0),
        )

    def type_text(self, text: str) -> None:
        for char in text:
            if char == "\r":
                continue
            keysym = _keysym_for_char(char)
            self.keysym(keysym, True)
            self.keysym(keysym, False)
            time.sleep(0.002)

    def key_combo(self, tokens: list[str]) -> None:
        keysyms = [keysym_for_token(token) for token in tokens]
        keysyms = [code for code in keysyms if code]
        if not keysyms:
            raise PortalError("Пустая комбинация клавиш.")
        for code in keysyms:
            self.keysym(code, True)
        time.sleep(0.02)
        for code in reversed(keysyms):
            self.keysym(code, False)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.session_handle and self.client._init_done:
            try:
                Gio, GLib = self.client.Gio, self.client.GLib
                self.client.bus.call_sync(
                    "org.freedesktop.portal.Desktop",
                    self.session_handle,
                    "org.freedesktop.portal.Session",
                    "Close",
                    GLib.Variant("()", ()),
                    None,
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                )
            except Exception:
                pass


class RemoteDesktopPortal:
    """Persistent RemoteDesktop session driven through a system-python helper."""

    def __init__(self, *, timeout: float = 180.0) -> None:
        self.timeout = float(timeout)
        self._proc: subprocess.Popen[str] | None = None
        self._ready = False
        self.stream_size: tuple[int, int] | None = None

    def _start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        python = system_gi_python()
        if not python:
            raise PortalError(
                "PyGObject (gi) недоступен: установите python3-gobject (system python)."
            )
        try:
            self._proc = subprocess.Popen(
                [python, str(Path(__file__).resolve()), "--rpc"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                env=os.environ.copy(),
            )
        except OSError as exc:
            raise PortalError(f"Не удалось запустить Wayland-портал helper: {exc}") from exc

    def _request(self, payload: dict[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
        self._start()
        assert self._proc is not None
        assert self._proc.stdin is not None and self._proc.stdout is not None
        try:
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            self._kill_proc()
            raise PortalError(f"Wayland-портал helper оборвал соединение: {exc}") from exc
        line = ""
        try:
            # readline blocks; helper applies its own portal timeout and returns a JSON line.
            line = self._proc.stdout.readline()
        except Exception as exc:
            self._kill_proc()
            raise PortalError(f"Ошибка чтения ответа Wayland-портала: {exc}") from exc
        if not line:
            self._kill_proc()
            raise PortalError("Wayland-портал helper не вернул ответ (процесс завершился).")
        try:
            response = json.loads(line)
        except json.JSONDecodeError as exc:
            self._kill_proc()
            raise PortalError(f"Некорректный ответ Wayland-портала: {line[:200]}") from exc
        if not isinstance(response, dict) or not response.get("ok"):
            message = response.get("error") if isinstance(response, dict) else None
            raise PortalError(str(message or "Wayland-портал отклонил действие."))
        return response

    def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._ready = False
        self.stream_size = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def ensure(self) -> None:
        if self._ready:
            return
        response = self._request({"op": "ensure", "timeout": self.timeout}, timeout=self.timeout + 20.0)
        size = response.get("screen_size")
        if isinstance(size, (list, tuple)) and len(size) >= 2:
            try:
                self.stream_size = (int(size[0]), int(size[1]))
            except (TypeError, ValueError):
                self.stream_size = None
        self._ready = True

    def screen_size(self) -> tuple[int, int] | None:
        self.ensure()
        return self.stream_size

    def mouse_move(self, x: int, y: int) -> None:
        self.ensure()
        self._request({"op": "move", "x": int(x), "y": int(y)})

    def button(self, button: str, pressed: bool) -> None:
        self.ensure()
        self._request({"op": "button", "button": str(button), "pressed": bool(pressed)})

    def scroll(self, direction: str, amount: int) -> None:
        self.ensure()
        self._request({"op": "scroll", "direction": str(direction), "amount": int(amount)})

    def type_text(self, text: str) -> None:
        self.ensure()
        self._request({"op": "type_text", "text": str(text)}, timeout=max(30.0, 10.0 + len(text) * 0.2))

    def key_combo(self, tokens: list[str]) -> None:
        self.ensure()
        self._request({"op": "key_combo", "tokens": [str(item) for item in tokens]})

    def close(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(json.dumps({"op": "close"}) + "\n")
                proc.stdin.flush()
                proc.stdout.readline()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
        self._kill_proc()


def _rpc_main() -> int:
    remote: RemoteDesktopInput | None = None
    for raw_line in sys.stdin:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            request = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            print(json.dumps({"ok": False, "error": f"bad json: {exc}"}), flush=True)
            continue
        if not isinstance(request, dict):
            print(json.dumps({"ok": False, "error": "request must be an object"}), flush=True)
            continue
        op = str(request.get("op") or "")
        try:
            if op == "screenshot":
                target = Path(str(request.get("target") or "")).expanduser()
                if not str(target):
                    raise PortalError("screenshot target is required")
                backend = _portal_screenshot_direct(
                    target, timeout=float(request.get("timeout") or 120.0)
                )
                response: dict[str, Any] = {"ok": True, "backend": backend}
            elif op == "ensure":
                remote = remote or RemoteDesktopInput(timeout=float(request.get("timeout") or 180.0))
                remote.ensure()
                response = {
                    "ok": True,
                    "screen_size": list(remote.stream_size) if remote.stream_size else None,
                }
            elif op == "close":
                if remote is not None:
                    remote.close()
                    remote = None
                print(json.dumps({"ok": True}), flush=True)
                break
            else:
                if remote is None:
                    raise PortalError("RemoteDesktop session is not initialized")
                if op == "move":
                    remote.mouse_move(int(request.get("x") or 0), int(request.get("y") or 0))
                elif op == "button":
                    remote.button(str(request.get("button") or "left"), bool(request.get("pressed")))
                elif op == "scroll":
                    remote.scroll(str(request.get("direction") or "down"), int(request.get("amount") or 1))
                elif op == "type_text":
                    remote.type_text(str(request.get("text") or ""))
                elif op == "key_combo":
                    remote.key_combo([str(item) for item in (request.get("tokens") or [])])
                else:
                    raise PortalError(f"unknown op: {op}")
                response = {"ok": True}
        except Exception as exc:
            response = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(response, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    if "--rpc" in sys.argv[1:]:
        raise SystemExit(_rpc_main())
    print("Use --rpc (internal helper).", file=sys.stderr)
    raise SystemExit(2)
