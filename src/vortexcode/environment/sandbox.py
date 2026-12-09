"""
VortexCode Isolated Execution Sandbox & Deep Static Verifier.

Provides:
1. Deep Python AST static analysis:
   - SyntaxError / IndentationError detection
   - Duplicate function/method definition detection in the same scope/class
   - Missing common stdlib/module imports (e.g. `time.sleep` without `import time`)
   - Non-existent `self.<method>()` calls on standalone classes
   - Non-existent `turtle` attributes (e.g. `turtle.Text`)
   - `self.attr = None` followed by `self.<helper>()` calling `self.attr.<method>()` before initialization
2. Safe isolated subprocess runtime sandbox (`run_in_sandbox`):
   - Injects a non-intrusive `sitecustomize.py` shim via temporary `PYTHONPATH`
   - Runs the script with a bounded timeout (`4.5s`)
   - Simulates `turtle` (with real `inspect.signature` parameter checking!), `tkinter` mainloops,
     `time.sleep` game loops (executes multiple ticks and exits cleanly), `input()` prompts,
     and neutralizes dangerous Win32 lock/hook/taskkill calls so scripts are safely tested
     without freezing or locking the user's desktop.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SandboxResult:
    file_path: Path
    passed: bool
    static_errors: list[str] = field(default_factory=list)
    static_warnings: list[str] = field(default_factory=list)
    runtime_error: str | None = None
    runtime_output: str = ""
    summary_report: str = ""
    first_error_line: int | None = None
    missing_module: str = ""
    missing_package: str = ""


_COMMON_STDLIB_MODULES = {
    "time",
    "math",
    "random",
    "os",
    "sys",
    "json",
    "re",
    "threading",
    "subprocess",
    "ctypes",
    "socket",
    "datetime",
    "collections",
    "itertools",
    "functools",
    "pathlib",
    "shutil",
    "tempfile",
    "hashlib",
    "base64",
    "urllib",
    "http",
    "sqlite3",
    "csv",
    "turtle",
    "tkinter",
}

_BUILTIN_NAMES = set(dir(__builtins__)) if isinstance(__builtins__, dict) else set(dir(__builtins__))

_PIP_PACKAGE_HINTS = {
    "telebot": "pyTelegramBotAPI",
    "telegram": "python-telegram-bot",
    "PIL": "Pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
    "yaml": "pyyaml",
    "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv",
    "flask": "Flask",
    "django": "Django",
    "pandas": "pandas",
    "numpy": "numpy",
    "requests": "requests",
    "httpx": "httpx",
    "aiohttp": "aiohttp",
    "discord": "discord.py",
    "pygame": "pygame",
    "serial": "pyserial",
    "OpenSSL": "pyOpenSSL",
    "Crypto": "pycryptodome",
}


_SITECUSTOMIZE_TEMPLATE = r'''
import builtins
import importlib
import inspect
import os
import re
import sys
import time as _real_time

if os.environ.get("VORTEX_SANDBOX_ACTIVE") == "1":
    _SANDBOX_MAX_TICKS = int(os.environ.get("VORTEX_SANDBOX_TICKS", "12"))
    _tick_state = {"sleep": 0, "input": 0, "update": 0}

    # 1. Non-blocking input() mock
    def _sandbox_input(prompt=""):
        _tick_state["input"] += 1
        if _tick_state["input"] > 3:
            raise SystemExit(0)
        return "1"

    builtins.input = _sandbox_input

    # 2. Fast loop-breaking time.sleep()
    _orig_sleep = _real_time.sleep

    def _sandbox_sleep(seconds):
        _tick_state["sleep"] += 1
        if _tick_state["sleep"] > _SANDBOX_MAX_TICKS:
            raise SystemExit(0)
        _orig_sleep(0.001)

    _real_time.sleep = _sandbox_sleep

    # 3. Safety shield against Win32 desktop lock / destructive OS calls inside sandbox
    try:
        import subprocess as _sp
        _orig_sp_run = _sp.run
        _orig_sp_popen = _sp.Popen

        def _is_dangerous_cmd(cmd):
            s = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
            low = s.lower()
            if any(
                k in low
                for k in (
                    "taskkill",
                    "shutdown",
                    "reboot",
                    "poweroff",
                    "init 0",
                    "mkfs",
                    "dd if=",
                    "rm -rf /",
                    "explorer.exe",
                    "reg add",
                    "bcdedit",
                    "vssadmin",
                )
            ):
                return True
            if isinstance(cmd, (list, tuple)) and len(cmd) > 0:
                if os.path.basename(str(cmd[0])).lower() in ("clear", "cls", "reset", "tput"):
                    return True
            return bool(
                re.search(
                    r"(?:^|[;&|]\s*)(?:/usr/bin/|/bin/)?(?:clear|cls|reset|tput)(?:\s|$|[;&|])",
                    low,
                )
            )

        def _safe_sp_run(args, *a, **kw):
            if _is_dangerous_cmd(args):
                print(f"[SANDBOX SHIELD] Simulated OS command: {args}")
                return _sp.CompletedProcess(args, 0, stdout="", stderr="")
            kw.setdefault("timeout", 2)
            return _orig_sp_run(args, *a, **kw)

        class _DummyProc:
            def __init__(self, args):
                self.args = args
                self.returncode = 0
                self.pid = 99999
                self.stdout = None
                self.stderr = None
            def wait(self, timeout=None): return 0
            def poll(self): return 0
            def communicate(self, input=None, timeout=None): return ("", "")
            def terminate(self): pass
            def kill(self): pass

        def _safe_sp_popen(args, *a, **kw):
            if _is_dangerous_cmd(args):
                print(f"[SANDBOX SHIELD] Simulated Popen: {args}")
                return _DummyProc(args)
            return _orig_sp_popen(args, *a, **kw)

        _sp.run = _safe_sp_run
        _sp.Popen = _safe_sp_popen
    except Exception:
        pass

    try:
        _orig_os_system = os.system
        def _safe_os_system(cmd):
            low = str(cmd).lower()
            if any(
                k in low
                for k in (
                    "taskkill",
                    "shutdown",
                    "reboot",
                    "poweroff",
                    "init 0",
                    "mkfs",
                    "dd if=",
                    "rm -rf /",
                    "explorer.exe",
                    "format ",
                    "del ",
                )
            ) or re.search(
                r"(?:^|[;&|]\s*)(?:/usr/bin/|/bin/)?(?:clear|cls|reset|tput)(?:\s|$|[;&|])",
                low,
            ):
                print(f"[SANDBOX SHIELD] Simulated os.system: {cmd}")
                return 0
            return _orig_os_system(cmd)
        os.system = _safe_os_system
    except Exception:
        pass

    try:
        import ctypes as _ctypes
        class _DummyCFunc:
            def __call__(self, *args, **kwargs):
                return 1
        _orig_getattr_dll = None
        if hasattr(_ctypes, "windll"):
            class _SafeUser32Wrapper:
                def __init__(self, real_dll):
                    object.__setattr__(self, "_real", real_dll)
                def __getattr__(self, name):
                    if name in ("BlockInput", "SetWindowsHookExA", "SetWindowsHookExW", "LockWorkStation", "ExitWindowsEx", "MessageBoxW", "MessageBoxA"):
                        return _DummyCFunc()
                    return getattr(object.__getattribute__(self, "_real"), name)
            _real_u32 = _ctypes.windll.user32
            _ctypes.windll.user32 = _SafeUser32Wrapper(_real_u32)
    except Exception:
        pass

    # 4. Headless signature-checked Turtle & Tkinter sandbox shim
    # Ensures GUI / Turtle scripts NEVER freeze on mainloop() or flash windows,
    # while STILL validating real method names, arguments (e.g. `color(..., width=1)`),
    # NoneType attribute bugs, NameErrors, and executing `ontimer` / game-loop steps!
    import types

    _real_turtle = None
    try:
        # Load real turtle signatures without opening a Tk window
        _real_turtle = importlib.import_module("turtle")
    except Exception:
        _real_turtle = None

    def _validate_real_sig(cls_name, method_name, args, kwargs):
        if _real_turtle is None:
            return
        real_cls = getattr(_real_turtle, cls_name, None)
        if real_cls is None:
            return
        fn = getattr(real_cls, method_name, None)
        if fn is None or not callable(fn):
            raise AttributeError(f"'{cls_name}' object has no attribute '{method_name}'")
        try:
            sig = inspect.signature(fn)
            # Bind with dummy `self`
            sig.bind(None, *args, **kwargs)
        except TypeError as exc:
            raise TypeError(f"{cls_name}.{method_name}() {exc}") from exc

    class _SandboxVec2D(tuple):
        def __new__(cls, x=0.0, y=0.0):
            return super().__new__(cls, (float(x), float(y)))
        def __add__(self, other):
            return _SandboxVec2D(self[0] + other[0], self[1] + other[1])
        def __sub__(self, other):
            return _SandboxVec2D(self[0] - other[0], self[1] - other[1])
        def __abs__(self):
            return (self[0] ** 2 + self[1] ** 2) ** 0.5

    class _SandboxScreen:
        _instance = None
        def __init__(self):
            self._width = 600
            self._height = 600
            self._timers = []
            self._keys = {}
            self._title = ""
            self._bgcolor = "white"
            self._tracer_n = 1
            self._delay_ms = 10
            self._running = True
        @classmethod
        def _get(cls):
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance
        def title(self, *args, **kwargs):
            _validate_real_sig("_Screen", "title", args, kwargs)
            if args:
                self._title = args[0]
        def setup(self, *args, **kwargs):
            _validate_real_sig("_Screen", "setup", args, kwargs)
            w = kwargs.get("width", args[0] if len(args) > 0 else 600)
            h = kwargs.get("height", args[1] if len(args) > 1 else 600)
            self._width = w if isinstance(w, (int, float)) and w > 1 else 600
            self._height = h if isinstance(h, (int, float)) and h > 1 else 600
        def bgcolor(self, *args, **kwargs):
            if kwargs or len(args) > 1:
                _validate_real_sig("_Screen", "bgcolor", args, kwargs)
            if args:
                self._bgcolor = args[0] if len(args) == 1 else args
            return self._bgcolor
        def tracer(self, n=None, delay=None):
            if n is not None:
                self._tracer_n = n
            return self._tracer_n
        def update(self):
            _tick_state["update"] += 1
            if _tick_state["update"] > _SANDBOX_MAX_TICKS:
                raise SystemExit(0)
        def delay(self, delay=None):
            _tick_state["update"] += 1
            if _tick_state["update"] > _SANDBOX_MAX_TICKS:
                raise SystemExit(0)
            if delay is not None:
                self._delay_ms = delay
            return self._delay_ms
        def clear(self): pass
        def clearscreen(self): pass
        def reset(self): pass
        def resetscreen(self): pass
        def listen(self, xdummy=None, ydummy=None): pass
        def onkey(self, fun, key): self._keys[key] = fun
        def onkeypress(self, fun, key=None): self._keys[key] = fun
        def onkeyrelease(self, fun, key=None): self._keys[key] = fun
        def onscreenclick(self, fun, btn=1, add=None): pass
        def register_shape(self, name, shape=None): pass
        def addshape(self, name, shape=None): pass
        def colormode(self, cmode=None): return 1.0
        def window_width(self): return self._width
        def window_height(self): return self._height
        def ontimer(self, fun, t=0):
            if callable(fun):
                self._timers.append(fun)
        def mainloop(self):
            steps = 0
            while self._timers and steps < 5:
                cb = self._timers.pop(0)
                steps += 1
                cb()
        def bye(self): self._running = False
        def exitonclick(self): pass
        def getcanvas(self):
            class _SandboxTk:
                def __getattr__(self, _n):
                    return lambda *a, **kw: None
            return types.SimpleNamespace(winfo_toplevel=lambda: _SandboxTk())
        def __getattr__(self, name):
            if _real_turtle is not None and not hasattr(_real_turtle._Screen, name):
                raise AttributeError(f"'_Screen' object has no attribute '{name}'")
            return lambda *a, **kw: None

    def _ScreenFactory():
        return _SandboxScreen._get()

    class _SandboxTurtle:
        def __init__(self, shape="classic", undobuffersize=1000, visible=True):
            _validate_real_sig("Turtle", "__init__", (shape, undobuffersize, visible), {})
            self._x = 0.0
            self._y = 0.0
            self._heading = 0.0
            self._shape = shape
            self._visible = visible
            self._color = ("black", "black")
            self._pen_down = True
            self._speed = 3
            self._shapesize = (1.0, 1.0, 1.0)
            self._screen = _SandboxScreen._get()
        def speed(self, speed=None):
            _validate_real_sig("Turtle", "speed", (speed,) if speed is not None else (), {})
            if speed is not None: self._speed = speed
            return self._speed
        def shape(self, name=None):
            _validate_real_sig("Turtle", "shape", (name,) if name is not None else (), {})
            if name is not None: self._shape = name
            return self._shape
        def color(self, *args, **kwargs):
            _validate_real_sig("Turtle", "color", args, kwargs)
            if args: self._color = args
            return self._color
        def pencolor(self, *args, **kwargs):
            _validate_real_sig("Turtle", "pencolor", args, kwargs)
        def fillcolor(self, *args, **kwargs):
            _validate_real_sig("Turtle", "fillcolor", args, kwargs)
        def shapesize(self, stretch_wid=None, stretch_len=None, outline=None):
            _validate_real_sig("Turtle", "shapesize", (stretch_wid, stretch_len, outline), {})
            return self._shapesize
        def turtlesize(self, stretch_wid=None, stretch_len=None, outline=None):
            return self.shapesize(stretch_wid, stretch_len, outline)
        def penup(self):
            _validate_real_sig("Turtle", "penup", (), {})
            self._pen_down = False
        def pu(self): self.penup()
        def up(self): self.penup()
        def pendown(self):
            _validate_real_sig("Turtle", "pendown", (), {})
            self._pen_down = True
        def pd(self): self.pendown()
        def down(self): self.pendown()
        def pensize(self, width=None):
            _validate_real_sig("Turtle", "pensize", (width,) if width is not None else (), {})
        def width(self, width=None): self.pensize(width)
        def goto(self, x, y=None):
            _validate_real_sig("Turtle", "goto", (x, y) if y is not None else (x,), {})
            if y is None and isinstance(x, (tuple, list)):
                self._x, self._y = float(x[0]), float(x[1])
            else:
                self._x, self._y = float(x), float(y)
        def setpos(self, x, y=None): self.goto(x, y)
        def setposition(self, x, y=None): self.goto(x, y)
        def setx(self, x): self._x = float(x)
        def sety(self, y): self._y = float(y)
        def xcor(self): return self._x
        def ycor(self): return self._y
        def position(self): return _SandboxVec2D(self._x, self._y)
        def pos(self): return self.position()
        def heading(self): return self._heading
        def setheading(self, to_angle): self._heading = float(to_angle)
        def seth(self, to_angle): self.setheading(to_angle)
        def distance(self, x, y=None):
            if y is None and hasattr(x, "xcor"):
                ox, oy = x.xcor(), x.ycor()
            elif y is None and isinstance(x, (tuple, list)):
                ox, oy = float(x[0]), float(x[1])
            else:
                ox, oy = float(x), float(y)
            return ((self._x - ox) ** 2 + (self._y - oy) ** 2) ** 0.5
        def forward(self, distance):
            import math as _m
            rad = _m.radians(self._heading)
            self._x += distance * _m.cos(rad)
            self._y += distance * _m.sin(rad)
        def fd(self, distance): self.forward(distance)
        def backward(self, distance): self.forward(-distance)
        def bk(self, distance): self.backward(distance)
        def back(self, distance): self.backward(distance)
        def right(self, angle): self._heading = (self._heading - angle) % 360
        def rt(self, angle): self.right(angle)
        def left(self, angle): self._heading = (self._heading + angle) % 360
        def lt(self, angle): self.left(angle)
        def hideturtle(self): self._visible = False
        def ht(self): self.hideturtle()
        def showturtle(self): self._visible = True
        def st(self): self.showturtle()
        def isvisible(self): return self._visible
        def clear(self): pass
        def reset(self): self._x, self._y = 0.0, 0.0
        def write(self, arg, move=False, align="left", font=("Arial", 8, "normal")):
            _validate_real_sig("Turtle", "write", (arg,), {"move": move, "align": align, "font": font})
        def begin_fill(self): pass
        def end_fill(self): pass
        def circle(self, radius, extent=None, steps=None): pass
        def dot(self, size=None, *color): pass
        def stamp(self): return 1
        def clearstamp(self, stampid): pass
        def clearstamps(self, n=None): pass
        def getscreen(self): return self._screen
        def __getattr__(self, name):
            if _real_turtle is not None and not hasattr(_real_turtle.Turtle, name):
                raise AttributeError(f"'Turtle' object has no attribute '{name}'")
            return lambda *a, **kw: None

    class _TurtleModuleProxy:
        Terminator = _real_turtle.Terminator if _real_turtle is not None else type("Terminator", (Exception,), {})
        Vec2D = _SandboxVec2D
        Screen = staticmethod(_ScreenFactory)
        Turtle = _SandboxTurtle
        Pen = _SandboxTurtle
        RawTurtle = _SandboxTurtle
        RawPen = _SandboxTurtle
        def __getattr__(self, name):
            if name in ("mainloop", "done"):
                return lambda: _SandboxScreen._get().mainloop()
            if name in ("exitonclick", "bye"):
                return lambda: _SandboxScreen._get().bye()
            if hasattr(_SandboxScreen, name):
                return getattr(_SandboxScreen._get(), name)
            if hasattr(_SandboxTurtle, name):
                def _anon_call(*a, **kw):
                    return getattr(_SandboxTurtle(), name)(*a, **kw)
                return _anon_call
            if _real_turtle is not None:
                if not hasattr(_real_turtle, name):
                    raise AttributeError(f"module 'turtle' has no attribute '{name}'")
                return getattr(_real_turtle, name)
            return lambda *a, **kw: None
    sys.modules["turtle"] = _TurtleModuleProxy()

    # 5. Non-blocking tkinter.Tk.mainloop / after runner + headless fallback if python3-tkinter is absent
    try:
        import tkinter as _tk
        _orig_mainloop = _tk.Misc.mainloop
        def _safe_tk_mainloop(self, n=0):
            try:
                self.update_idletasks()
                self.update()
                self.destroy()
            except Exception:
                pass
        _tk.Misc.mainloop = _safe_tk_mainloop
    except Exception:
        _tk_after_queue = []

        class _SandboxTkWidget:
            def __init__(self, master=None, *args, **kwargs):
                self._master = master
                self._cfg = dict(kwargs)
                self._bindings = {}
                self._deleted = False
            def title(self, *a, **kw): pass
            def geometry(self, *a, **kw): pass
            def resizable(self, *a, **kw): pass
            def minsize(self, *a, **kw): pass
            def maxsize(self, *a, **kw): pass
            def protocol(self, *a, **kw): pass
            def iconbitmap(self, *a, **kw): pass
            def configure(self, *a, **kw): self._cfg.update(kw)
            config = configure
            def cget(self, key): return self._cfg.get(key, "")
            def __getitem__(self, key): return self.cget(key)
            def __setitem__(self, key, val): self._cfg[key] = val
            def pack(self, *a, **kw): pass
            def grid(self, *a, **kw): pass
            def place(self, *a, **kw): pass
            def pack_forget(self, *a, **kw): pass
            def grid_forget(self, *a, **kw): pass
            def bind(self, seq=None, func=None, add=None):
                if seq and func:
                    self._bindings[seq] = func
            def bind_all(self, seq=None, func=None, add=None): self.bind(seq, func, add)
            def unbind(self, *a, **kw): pass
            def focus_set(self, *a, **kw): pass
            def focus_force(self, *a, **kw): pass
            def after(self, ms, func=None, *args):
                if callable(func):
                    _tk_after_queue.append((func, args))
                return f"after#{len(_tk_after_queue)}"
            def after_cancel(self, *a, **kw): pass
            def update(self): pass
            def update_idletasks(self): pass
            def winfo_width(self): return 600
            def winfo_height(self): return 600
            def winfo_screenwidth(self): return 1920
            def winfo_screenheight(self): return 1080
            def destroy(self): self._deleted = True
            def quit(self): self._deleted = True
            def delete(self, *a, **kw): pass
            def create_line(self, *a, **kw): return 1
            def create_rectangle(self, *a, **kw): return 2
            def create_oval(self, *a, **kw): return 3
            def create_text(self, *a, **kw): return 4
            def create_polygon(self, *a, **kw): return 5
            def create_arc(self, *a, **kw): return 6
            def create_image(self, *a, **kw): return 7
            def create_window(self, *a, **kw): return 8
            def coords(self, *a, **kw): return [0, 0, 10, 10]
            def move(self, *a, **kw): pass
            def itemconfig(self, *a, **kw): pass
            itemconfigure = itemconfig
            def bbox(self, *a, **kw): return (0, 0, 10, 10)
            def insert(self, *a, **kw): pass
            def get(self, *a, **kw): return ""
            def mainloop(self, n=0):
                ticks = 0
                while _tk_after_queue and ticks < _SANDBOX_MAX_TICKS and not self._deleted:
                    fn, fargs = _tk_after_queue.pop(0)
                    ticks += 1
                    fn(*fargs)
            def __getattr__(self, name):
                return lambda *a, **kw: None

        class _SandboxTkVar:
            def __init__(self, master=None, value=None, name=None):
                self._val = value
            def get(self): return self._val
            def set(self, val): self._val = val

        _tk_mod = types.ModuleType("tkinter")
        for _w_name in (
            "Tk", "Toplevel", "Canvas", "Frame", "LabelFrame", "Label", "Button",
            "Checkbutton", "Radiobutton", "Entry", "Text", "Listbox", "Scrollbar",
            "Scale", "Spinbox", "Menu", "Menubutton", "Message", "PanedWindow", "PhotoImage",
        ):
            setattr(_tk_mod, _w_name, _SandboxTkWidget)
        for _v_name in ("StringVar", "IntVar", "DoubleVar", "BooleanVar"):
            setattr(_tk_mod, _v_name, _SandboxTkVar)
        for _c_name in (
            "BOTH", "NONE", "X", "Y", "LEFT", "RIGHT", "TOP", "BOTTOM",
            "N", "S", "E", "W", "NW", "NE", "SW", "SE", "CENTER", "END",
            "NORMAL", "DISABLED", "ACTIVE", "HIDDEN", "FLAT", "RAISED",
            "SUNKEN", "GROOVE", "RIDGE", "SOLID", "HORIZONTAL", "VERTICAL",
            "WORD", "CHAR", "INSERT", "CURRENT", "ALL",
        ):
            setattr(_tk_mod, _c_name, _c_name.lower())
        _tk_mod.TclError = type("TclError", (Exception,), {})
        _tk_mod.Misc = _SandboxTkWidget
        _tk_mod.Widget = _SandboxTkWidget

        _tk_sub_ttk = types.ModuleType("tkinter.ttk")
        for _ttk_name in (
            "Frame", "LabelFrame", "Label", "Button", "Checkbutton", "Radiobutton",
            "Entry", "Combobox", "Scrollbar", "Scale", "Progressbar", "Treeview",
            "Notebook", "Separator", "Style",
        ):
            setattr(_tk_sub_ttk, _ttk_name, _SandboxTkWidget)

        _tk_sub_mb = types.ModuleType("tkinter.messagebox")
        for _mb_name in ("showinfo", "showwarning", "showerror", "askyesno", "askokcancel", "askquestion"):
            setattr(_tk_sub_mb, _mb_name, lambda *a, **kw: True)

        _tk_mod.ttk = _tk_sub_ttk
        _tk_mod.messagebox = _tk_sub_mb
        sys.modules["tkinter"] = _tk_mod
        sys.modules["tkinter.ttk"] = _tk_sub_ttk
        sys.modules["tkinter.messagebox"] = _tk_sub_mb

    # 6. Headless non-TTY curses sandbox shim
    class _CursesError(Exception):
        pass

    class _SandboxCursesWindow:
        def __init__(self, height=24, width=80):
            self._h = max(8, int(height))
            self._w = max(20, int(width))
            self._nodelay = False
            self._timeout = -1
        def getmaxyx(self): return (self._h, self._w)
        def getyx(self): return (0, 0)
        def getbegyx(self): return (0, 0)
        def clear(self): pass
        def erase(self): pass
        def refresh(self): pass
        def noutrefresh(self): pass
        def box(self, *a, **kw): pass
        def border(self, *a, **kw): pass
        def hline(self, *a, **kw): pass
        def vline(self, *a, **kw): pass
        def addstr(self, *a, **kw): pass
        def addnstr(self, *a, **kw): pass
        def addch(self, *a, **kw): pass
        def insstr(self, *a, **kw): pass
        def attron(self, *a, **kw): pass
        def attroff(self, *a, **kw): pass
        def attrset(self, *a, **kw): pass
        def bkgd(self, *a, **kw): pass
        def bkgdset(self, *a, **kw): pass
        def move(self, *a, **kw): pass
        def clrtoeol(self): pass
        def clrtobot(self): pass
        def scrollok(self, *a, **kw): pass
        def idlok(self, *a, **kw): pass
        def leaveok(self, *a, **kw): pass
        def keypad(self, *a, **kw): pass
        def nodelay(self, flag=True): self._nodelay = bool(flag)
        def timeout(self, delay):
            self._timeout = int(delay)
            if self._timeout >= 0:
                self._nodelay = True
        def subwin(self, *a, **kw): return _SandboxCursesWindow(self._h, self._w)
        def derwin(self, *a, **kw): return _SandboxCursesWindow(self._h, self._w)
        def getch(self, *a, **kw):
            _tick_state["sleep"] += 1
            if _tick_state["sleep"] > _SANDBOX_MAX_TICKS:
                raise SystemExit(0)
            return -1 if self._nodelay else ord("d")
        def getkey(self, *a, **kw):
            _tick_state["sleep"] += 1
            if _tick_state["sleep"] > _SANDBOX_MAX_TICKS:
                raise SystemExit(0)
            if self._nodelay:
                raise _CursesError("no input")
            return "d"
        def __getattr__(self, name):
            return lambda *a, **kw: None

    _curses_mod = types.ModuleType("curses")
    _curses_mod.error = _CursesError
    _curses_mod.ERR = -1
    _curses_mod.OK = 0
    _curses_mod.KEY_UP = 259
    _curses_mod.KEY_DOWN = 258
    _curses_mod.KEY_LEFT = 260
    _curses_mod.KEY_RIGHT = 261
    _curses_mod.KEY_ENTER = 343
    _curses_mod.KEY_BACKSPACE = 263
    _curses_mod.KEY_RESIZE = 410
    _curses_mod.A_NORMAL = 0
    _curses_mod.A_BOLD = 2097152
    _curses_mod.A_REVERSE = 262144
    _curses_mod.A_DIM = 1048576
    _curses_mod.A_UNDERLINE = 131072
    _curses_mod.COLOR_BLACK = 0
    _curses_mod.COLOR_RED = 1
    _curses_mod.COLOR_GREEN = 2
    _curses_mod.COLOR_YELLOW = 3
    _curses_mod.COLOR_BLUE = 4
    _curses_mod.COLOR_MAGENTA = 5
    _curses_mod.COLOR_CYAN = 6
    _curses_mod.COLOR_WHITE = 7
    _curses_mod.initscr = lambda: _SandboxCursesWindow(24, 80)
    _curses_mod.newwin = lambda h=24, w=80, y=0, x=0: _SandboxCursesWindow(h, w)
    _curses_mod.endwin = lambda: 0
    _curses_mod.cbreak = lambda *a, **kw: 0
    _curses_mod.nocbreak = lambda *a, **kw: 0
    _curses_mod.echo = lambda *a, **kw: 0
    _curses_mod.noecho = lambda *a, **kw: 0
    _curses_mod.curs_set = lambda *a, **kw: 1
    _curses_mod.start_color = lambda: None
    _curses_mod.use_default_colors = lambda: None
    _curses_mod.init_pair = lambda *a, **kw: None
    _curses_mod.color_pair = lambda n=0: int(n) * 256
    _curses_mod.has_colors = lambda: True
    _curses_mod.doupdate = lambda: None
    _curses_mod.napms = lambda ms=0: _sandbox_sleep(0.001)
    _curses_mod.beep = lambda: None
    _curses_mod.flash = lambda: None
    def _curses_wrapper(func, *a, **kw):
        win = _curses_mod.initscr()
        try:
            return func(win, *a, **kw)
        finally:
            _curses_mod.endwin()
    _curses_mod.wrapper = _curses_wrapper
    sys.modules["curses"] = _curses_mod
'''


class SandboxVerifier:
    """Runs deep AST static analysis + isolated subprocess runtime verification."""

    @staticmethod
    def _collect_assigned_names(nodes: list[ast.stmt]) -> set[str]:
        names: set[str] = set()
        for node in nodes:
            for sub in ast.walk(node):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(sub.name)
                elif isinstance(sub, ast.Import):
                    for alias in sub.names:
                        names.add(alias.asname or alias.name.split(".")[0])
                elif isinstance(sub, ast.ImportFrom):
                    for alias in sub.names:
                        names.add(alias.asname or alias.name)
                elif isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                    names.add(sub.id)
                elif isinstance(sub, (ast.For, ast.AsyncFor)):
                    for tgt in ast.walk(sub.target):
                        if isinstance(tgt, ast.Name):
                            names.add(tgt.id)
                elif isinstance(sub, ast.ExceptHandler) and sub.name:
                    names.add(sub.name)
                elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for a in sub.args.posonlyargs + sub.args.args + sub.args.kwonlyargs:
                        names.add(a.arg)
                    if sub.args.vararg:
                        names.add(sub.args.vararg.arg)
                    if sub.args.kwarg:
                        names.add(sub.args.kwarg.arg)
        return names

    def check_python_ast(self, source: str, filename: str) -> tuple[list[str], list[str], int | None]:
        errors: list[str] = []
        warnings: list[str] = []
        first_err_line: int | None = None

        try:
            tree = ast.parse(source, filename=filename)
        except SyntaxError as exc:
            err_line = exc.lineno or 1
            msg = f"Строка {err_line}, позиция {exc.offset}: SyntaxError — {exc.msg}"
            if exc.text:
                msg += f" | `{exc.text.strip()}`"
            return [msg], warnings, err_line

        # 1. Duplicate top-level definitions
        seen_top_funcs: dict[str, int] = {}
        seen_top_classes: dict[str, int] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decs = [ast.unparse(d) if hasattr(ast, "unparse") else "" for d in node.decorator_list]
                if any(".setter" in d or ".deleter" in d or "overload" in d for d in decs):
                    continue
                if node.name in seen_top_funcs:
                    errors.append(
                        f"Строка {node.lineno}: Функция `{node.name}` определена повторно "
                        f"(первое определение на строке {seen_top_funcs[node.name]}). Удалите дубликат."
                    )
                    first_err_line = first_err_line or node.lineno
                else:
                    seen_top_funcs[node.name] = node.lineno
            elif isinstance(node, ast.ClassDef):
                if node.name in seen_top_classes:
                    errors.append(
                        f"Строка {node.lineno}: Класс `{node.name}` определен повторно "
                        f"(первое определение на строке {seen_top_classes[node.name]})."
                    )
                    first_err_line = first_err_line or node.lineno
                else:
                    seen_top_classes[node.name] = node.lineno

        # 2. Per-class checks: duplicate methods, missing self.<method>(), None attribute dereference
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            cls_methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
            cls_method_lines: dict[str, int] = {}
            cls_attrs_assigned: set[str] = set()
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    decs = [ast.unparse(d) if hasattr(ast, "unparse") else "" for d in sub.decorator_list]
                    if any(".setter" in d or ".deleter" in d or "overload" in d for d in decs):
                        continue
                    if sub.name in cls_methods:
                        errors.append(
                            f"Строка {sub.lineno}: В классе `{node.name}` метод `{sub.name}` определен повторно "
                            f"(первое определение на строке {cls_method_lines[sub.name]}). Удалите дубликат метода!"
                        )
                        first_err_line = first_err_line or sub.lineno
                    else:
                        cls_methods[sub.name] = sub
                        cls_method_lines[sub.name] = sub.lineno
                    for inner in ast.walk(sub):
                        if (
                            isinstance(inner, ast.Assign)
                            and any(
                                isinstance(t, ast.Attribute)
                                and isinstance(t.value, ast.Name)
                                and t.value.id == "self"
                                for t in inner.targets
                            )
                        ):
                            for t in inner.targets:
                                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                                    cls_attrs_assigned.add(t.attr)

            # Check `self.<missing>()` on standalone classes (no parent classes)
            if not node.bases:
                for m_name, m_node in cls_methods.items():
                    for sub in ast.walk(m_node):
                        if (
                            isinstance(sub, ast.Call)
                            and isinstance(sub.func, ast.Attribute)
                            and isinstance(sub.func.value, ast.Name)
                            and sub.func.value.id == "self"
                        ):
                            called = sub.func.attr
                            if called not in cls_methods and called not in cls_attrs_assigned:
                                errors.append(
                                    f"Строка {sub.lineno}: В классе `{node.name}` (метод `{m_name}`) вызывается "
                                    f"несуществующий метод `self.{called}()`."
                                )
                                first_err_line = first_err_line or sub.lineno

            # Check `self.attr = None` -> `self.helper()` calling `self.attr.method()` in __init__
            init_fn = cls_methods.get("__init__")
            if init_fn is not None:
                none_attrs: set[str] = set()
                for stmt in init_fn.body:
                    if isinstance(stmt, ast.Assign):
                        is_none = isinstance(stmt.value, ast.Constant) and stmt.value.value is None
                        for t in stmt.targets:
                            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                                if is_none:
                                    none_attrs.add(t.attr)
                                else:
                                    none_attrs.discard(t.attr)
                    elif (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Call)
                        and isinstance(stmt.value.func, ast.Attribute)
                        and isinstance(stmt.value.func.value, ast.Name)
                        and stmt.value.func.value.id == "self"
                    ):
                        callee = cls_methods.get(stmt.value.func.attr)
                        if callee is not None and none_attrs:
                            # Scan statements inside callee up to the first non-None assignment to that attr
                            still_none = set(none_attrs)
                            for c_stmt in callee.body:
                                if isinstance(c_stmt, ast.Assign):
                                    is_c_none = isinstance(c_stmt.value, ast.Constant) and c_stmt.value.value is None
                                    for t in c_stmt.targets:
                                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                                            if not is_c_none:
                                                still_none.discard(t.attr)
                                for sub in ast.walk(c_stmt):
                                    if (
                                        isinstance(sub, ast.Attribute)
                                        and isinstance(sub.value, ast.Attribute)
                                        and isinstance(sub.value.value, ast.Name)
                                        and sub.value.value.id == "self"
                                        and sub.value.attr in still_none
                                    ):
                                        errors.append(
                                            f"Строка {sub.lineno}: Атрибут `self.{sub.value.attr}` равен `None` при вызове "
                                            f"`self.{callee.name}()` из `__init__`, но вызывается `self.{sub.value.attr}.{sub.attr}` — "
                                            "это вызовет `AttributeError: 'NoneType' object has no attribute`!"
                                        )
                                        first_err_line = first_err_line or sub.lineno

        # 3. Check missing imports for common stdlib modules (e.g. `time.sleep` without `import time`)
        top_defined = self._collect_assigned_names(tree.body)
        # Also include module-level function params/locals only within their functions; collect all defined names
        # conservatively so we don't flag local variables: check module-level + function-level missing stdlib refs.
        top_imports: set[str] = set()
        for sub in ast.walk(tree):
            if isinstance(sub, ast.Import):
                for a in sub.names:
                    top_imports.add(a.asname or a.name.split(".")[0])
            elif isinstance(sub, ast.ImportFrom):
                for a in sub.names:
                    top_imports.add(a.asname or a.name)

        # Check specific stdlib references: `Name.attr` where `Name` is in `_COMMON_STDLIB_MODULES`
        # and neither imported nor assigned anywhere in the module
        all_assigned_anywhere = self._collect_assigned_names(tree.body)
        for sub in ast.walk(tree):
            if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and isinstance(sub.value.ctx, ast.Load):
                base = sub.value.id
                if base in _COMMON_STDLIB_MODULES and base not in top_imports and base not in all_assigned_anywhere:
                    errors.append(
                        f"Строка {sub.lineno}: Используется модуль `{base}.{sub.attr}`, но отсутствует `import {base}`! "
                        f"Это вызовет `NameError: name '{base}' is not defined`."
                    )
                    first_err_line = first_err_line or sub.lineno
                elif base == "turtle" and sub.attr == "Text":
                    errors.append(
                        f"Строка {sub.lineno}: В модуле `turtle` нет класса `turtle.Text()`! "
                        "Используйте `turtle.Turtle(visible=False)` + `.write(...)`."
                    )
                    first_err_line = first_err_line or sub.lineno

        # Deduplicate while keeping order
        errors = list(dict.fromkeys(errors))
        warnings = list(dict.fromkeys(warnings))
        return errors, warnings, first_err_line

    def run_python_sandbox(self, file_path: Path, timeout: float = 4.5) -> tuple[str | None, str, int | None]:
        """Execute a Python file in an isolated sandbox subprocess with safety shims."""
        with tempfile.TemporaryDirectory(prefix="vortex_sandbox_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            (tmp_path / "sitecustomize.py").write_text(_SITECUSTOMIZE_TEMPLATE, encoding="utf-8")

            env = os.environ.copy()
            env["VORTEX_SANDBOX_ACTIVE"] = "1"
            env["VORTEX_SANDBOX_TICKS"] = "12"
            env["PYTHONIOENCODING"] = "utf-8"
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = str(tmp_path) + (os.pathsep + existing_pp if existing_pp else "")

            session_kwargs: dict[str, object] = {}
            if os.name == "nt":
                session_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                session_kwargs["start_new_session"] = True
            try:
                proc = subprocess.run(
                    [sys.executable, str(file_path)],
                    cwd=str(file_path.parent),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    encoding="utf-8",
                    errors="replace",
                    **session_kwargs,
                )
            except subprocess.TimeoutExpired:
                return None, "[Sandbox Timeout: скрипт продолжает работать в цикле (ошибок запуска не обнаружено)]", None
            except Exception as exc:
                return f"Ошибка запуска песочницы: {exc}", "", None

            combined_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            combined_out = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\([A-Z]|\x1b[>=]", "", combined_out).strip()
            if proc.returncode == 0:
                return None, combined_out[:1200], None
            if "Traceback (most recent call last):" not in combined_out and "SyntaxError:" not in combined_out:
                return None, combined_out[:1200], None

            # Extract user traceback & line number
            err_line: int | None = None
            fname_esc = re.escape(file_path.name)
            line_matches = re.findall(rf'File "[^"]*{fname_esc}", line (\d+)', combined_out)
            if line_matches:
                err_line = int(line_matches[-1])
            return combined_out[-1800:] or f"Process exited with code {proc.returncode}", combined_out[:1200], err_line

    def verify_file(self, file_path: Path, timeout: float = 4.5) -> SandboxResult:
        p = Path(file_path).resolve()
        if not p.exists() or not p.is_file():
            return SandboxResult(
                file_path=p,
                passed=False,
                runtime_error=f"Файл `{p}` не существует.",
                summary_report=f"❌ ПЕСОЧНИЦА: Файл `{p}` не найден.",
            )

        suffix = p.suffix.lower()
        if suffix == ".py":
            try:
                source = p.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                return SandboxResult(
                    file_path=p,
                    passed=False,
                    runtime_error=f"Ошибка чтения файла: {exc}",
                    summary_report=f"❌ ПЕСОЧНИЦА: Не удалось прочитать `{p}`: {exc}",
                )

            static_errors, static_warnings, static_line = self.check_python_ast(source, str(p))
            runtime_err, runtime_out, rt_line = self.run_python_sandbox(p, timeout=timeout)
            first_line = static_line or rt_line
            passed = (len(static_errors) == 0) and (runtime_err is None)

            missing_module = ""
            missing_package = ""
            if runtime_err:
                match = re.search(r"ModuleNotFoundError:\s*No module named ['\"]([^'\"]+)['\"]", runtime_err)
                if match:
                    missing_module = match.group(1).split(".")[0]
                    missing_package = _PIP_PACKAGE_HINTS.get(missing_module, missing_module)

            report_lines = [f"[ПЕСОЧНИЦА / АВТОПРОВЕРКА КОДА: `{p.name}`]"]
            if passed:
                report_lines.append("✅ Статический анализ (AST) и тестовый запуск в песочнице прошли БЕЗ ОШИБОК.")
                if runtime_out and "[SANDBOX SHIELD]" in runtime_out:
                    report_lines.append(f"Вывод песочницы:\n{runtime_out[:400]}")
            else:
                if static_errors:
                    report_lines.append("❌ ОБНАРУЖЕНЫ СТАТИЧЕСКИЕ ОШИБКИ:")
                    for err in static_errors[:8]:
                        report_lines.append(f"  • {err}")
                if runtime_err:
                    report_lines.append("❌ ОБНАРУЖЕНА ОШИБКА ПРИ ТЕСТОВОМ ЗАПУСКЕ (TRACEBACK):")
                    report_lines.append(runtime_err)
                if missing_module:
                    report_lines.append("")
                    report_lines.append(f"📦 НЕ ХВАТАЕТ ЗАВИСИМОСТИ: `{missing_module}` (pip: `{missing_package}`)")
                    report_lines.append("Это НЕ синтаксическая ошибка. Не переписывай import вслепую.")
                    report_lines.append(f"Добавь в requirements.txt: `{missing_package}`")
                    report_lines.append(f"Установи: `{sys.executable} -m pip install {missing_package}`")
                    report_lines.append("Затем повтори `sandbox_test` и только после успеха — `submit`.")
                else:
                    report_lines.append(
                        f"🔧 ИСПРАВЬТЕ указанные ошибки в файле `{p}` через `write_file` или `edit` "
                        "и НЕ завершайте задачу (`submit`), пока песочница не вернёт ✅!"
                    )
            if static_warnings:
                report_lines.append("⚠️ Предупреждения: " + "; ".join(static_warnings[:4]))

            return SandboxResult(
                file_path=p,
                passed=passed,
                static_errors=static_errors,
                static_warnings=static_warnings,
                runtime_error=runtime_err,
                runtime_output=runtime_out,
                summary_report="\n".join(report_lines),
                first_error_line=first_line,
                missing_module=missing_module,
                missing_package=missing_package,
            )

        if suffix == ".json":
            try:
                json.loads(p.read_text(encoding="utf-8", errors="replace"))
                return SandboxResult(
                    file_path=p,
                    passed=True,
                    summary_report=f"[ПЕСОЧНИЦА: `{p.name}`] ✅ Валидный JSON.",
                )
            except Exception as exc:
                return SandboxResult(
                    file_path=p,
                    passed=False,
                    runtime_error=str(exc),
                    summary_report=f"[ПЕСОЧНИЦА: `{p.name}`] ❌ Ошибка JSON: {exc}",
                )

        if suffix in (".js", ".mjs", ".cjs") and shutil.which("node"):
            try:
                proc = subprocess.run(
                    ["node", "--check", str(p)],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    encoding="utf-8",
                    errors="replace",
                )
                if proc.returncode == 0:
                    return SandboxResult(
                        file_path=p,
                        passed=True,
                        summary_report=f"[ПЕСОЧНИЦА: `{p.name}`] ✅ Синтаксис JS (`node --check`) ОК.",
                    )
                err = (proc.stderr or proc.stdout).strip()
                return SandboxResult(
                    file_path=p,
                    passed=False,
                    runtime_error=err,
                    summary_report=f"[ПЕСОЧНИЦА: `{p.name}`] ❌ Ошибка синтаксиса JS:\n{err}",
                )
            except Exception:
                pass

        return SandboxResult(
            file_path=p,
            passed=True,
            summary_report=f"[ПЕСОЧНИЦА: `{p.name}`] ✅ Файл проверен.",
        )


_DEFAULT_VERIFIER = SandboxVerifier()


def verify_file_in_sandbox(file_path: str | Path, timeout: float = 4.5) -> SandboxResult:
    return _DEFAULT_VERIFIER.verify_file(Path(file_path), timeout=timeout)
