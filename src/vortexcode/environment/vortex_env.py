"""
VortexEnv — Cross-Platform Agent-Computer Interface (ACI) & CyberSec Execution Environment.

Implements all SWE-agent 1.0 + SWE-agent 0.7 + EnIGMA (Cybersecurity) ACI primitives
natively on Windows and Linux, plus shell subprocess execution and unified diff tracking.
"""

from __future__ import annotations

import ast
import base64
import codecs
import difflib
import hashlib
import json
import os
import queue
import re
import shlex
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import requests
from pydantic import BaseModel, Field

from vortexcode import REPO_ROOT
from vortexcode.agent.orchestrator import SubagentOrchestrator
from vortexcode.attachments.manager import (
    AttachmentManager,
    compute_shannon_entropy,
    detect_magic_signature,
    extract_ascii_strings,
)
from vortexcode.environment.repo import RepoConfig
from vortexcode.environment.sandbox import SandboxResult, verify_file_in_sandbox
from vortexcode.exceptions import CommandTimeoutError
from vortexcode.harness.inheritance import CodeInheritanceEngine
from vortexcode.harness.telemetry import HarnessTracer
from vortexcode.harness.verifier import ExecutionHarness
from vortexcode.memory.context_memory import AIMemoryManager
from vortexcode.plugins.base import PluginsSettings, create_default_plugin_manager
from vortexcode.plugin_system import get_root_plugin_manager

SUBMIT_MARKER = "<<<VORTEX_SUBMIT>>>"
FORFEIT_MARKER = "<<<VORTEX_FORFEIT>>>"

_COMPUTER_COMMANDS = {
    "computer_status", "computer_help", "computer_capabilities",
    "screenshot", "screen_shot", "screen_size",
    "mouse_position", "mouse_move", "mouse_click", "click",
    "mouse_double_click", "mouse_right_click", "mouse_drag", "mouse_scroll",
    "type_text", "write_text", "key_press", "press_key", "hotkey", "key_combo",
    "set_wallpaper", "wallpaper_set", "wallpaper_status",
    "wallpaper_restore", "restore_wallpaper",
    "computer_backups", "backups_list", "computer_cleanup", "cleanup_backups",
}

_THREE_D_COMMANDS = {
    "make_3d_game", "create_3d_game",
    "list_3d_games", "run_3d_game", "open_3d_editor", "delete_3d_game",
}

_RELEASE_COMMANDS = {
    "docker_gate", "container_gate", "docker_test",
}


def _strip_shell_wrapper(action: str) -> str:
    """Accept model-style `shell <cmd>` / `shell: <cmd>` prefixes transparently."""
    raw = (action or "").strip()
    match = re.match(r"(?is)^shell(?:\s*:\s*|\s+)(.+)$", raw)
    if not match:
        return action
    rest = match.group(1).strip()
    if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in {"'", '"'}:
        rest = rest[1:-1]
    return rest

BINARY_OR_IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff",
    ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".pyc", ".pyd", ".class",
    ".gguf", ".safetensors", ".pt", ".pth", ".onnx",
    ".mp3", ".mp4", ".wav", ".avi", ".mkv", ".mov",
    ".sqlite", ".db", ".pcap", ".pcapng",
    ".docx", ".docm", ".doc", ".xlsx", ".xlsm", ".xls",
    ".pptx", ".pptm", ".ppt", ".odt", ".ods", ".odp",
    ".rtf",
}


_PLACEHOLDER_MARKERS = (
    "готовый рабочий код",
    "готовый код",
    "your code here",
    "твой код здесь",
    "код здесь",
    "insert code here",
    "todo: implement",
    "implement this",
    "напишите код",
    "напиши код здесь",
    "rest of the code",
    "остальной код",
)


def is_placeholder_file_content(content: str) -> bool:
    """True when a write_file body is only a stub/placeholder rather than real code."""

    text = (content or "").strip()
    if not text:
        return True
    lines = text.splitlines()
    if len(lines) <= 12:
        low = text.lower()
        if any(marker in low for marker in _PLACEHOLDER_MARKERS):
            return True
    meaningful: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*", "--")):
            continue
        if stripped in ("pass", "...", "end_of_file", "end_of_edit", "EOF", "```"):
            continue
        meaningful.append(stripped)
    return not meaningful


def get_default_desktop_dir() -> Path:
    """Return user's Desktop directory (localized on Linux if present), creating fallback if needed."""
    for candidate_name in ("Рабочий стол", "Desktop"):
        cand = (Path.home() / candidate_name).resolve()
        if cand.exists() and cand.is_dir():
            return cand

    try:
        user_dirs = Path.home() / ".config" / "user-dirs.dirs"
        if user_dirs.exists():
            for line in user_dirs.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("XDG_DESKTOP_DIR="):
                    raw_val = line.split("=", 1)[1].strip().strip('"').replace("$HOME", str(Path.home()))
                    xdg_desk = Path(raw_val).expanduser().resolve()
                    if xdg_desk.exists() and xdg_desk.is_dir():
                        return xdg_desk
    except Exception:
        pass

    desk_name = "Desktop" if sys.platform in ("win32", "darwin") else "Рабочий стол"
    desk = (Path.home() / desk_name).resolve()
    try:
        desk.mkdir(parents=True, exist_ok=True)
    except Exception:
        return Path.cwd()
    return desk


def is_binary_or_image_file(path: Path | str | None) -> bool:
    """Return True if path is an image or binary file that must never be opened as text source."""
    if not path:
        return False
    p = Path(str(path))
    if p.suffix.lower() in BINARY_OR_IMAGE_EXTENSIONS:
        return True
    try:
        if p.exists() and p.is_file():
            head = p.read_bytes()[:2048]
            if b"\x00" in head or head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"PK\x03\x04", b"%PDF", b"MZ")):
                return True
    except Exception:
        pass
    return False


def _coerce_cell(value: str) -> object:
    """Convert cell text: '=A1+B1' stays a formula, numbers become int/float."""
    if not isinstance(value, str) or not value.strip():
        return value
    stripped = value.strip()
    if stripped.startswith("=") and len(stripped) > 1:
        return stripped
    try:
        number = float(stripped.replace(",", ".").replace(" ", ""))
        if number.is_integer() and abs(number) < 2**53:
            return int(number)
        return number
    except ValueError:
        return value


def _try_add_chart(workbook: Any, worksheet: Any, spec: str) -> bool:
    """Add a native Excel chart from the last table rows of the sheet.

    Spec: `<bar|line|pie> [title]`. Anchors into columns right of the data.
    """
    try:
        from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    except ImportError:
        return False
    parts = spec.split(None, 1)
    kind = parts[0].lower() if parts else ""
    title = parts[1].strip() if len(parts) > 1 else ""
    max_row = worksheet.max_row
    max_col = worksheet.max_column
    if max_row < 2 or max_col < 2:
        return False
    chart = {"bar": BarChart, "line": LineChart, "pie": PieChart}.get(kind, BarChart)()
    chart.title = title or "Chart"
    data = Reference(worksheet, min_col=1, min_row=1, max_col=max_col, max_row=max_row)
    cats = Reference(worksheet, min_col=1, min_row=2, max_row=max_row)
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(cats)
    if kind == "pie":
        chart.data = Reference(worksheet, min_col=2, min_row=1, max_col=max_col, max_row=max_row)
    anchor = f"{_col_letter(max_col + 2)}1"
    worksheet.add_chart(chart, anchor)
    return True


def _col_letter(index: int) -> str:
    """1 -> A, 27 -> AA ..."""
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


class EnvironmentConfig(BaseModel):
    workspace_dir: Path = Field(default_factory=Path.cwd)
    repo: RepoConfig = Field(default_factory=RepoConfig)
    window_size: int = 200
    overlap: int = 2
    execution_timeout: int = 45
    enable_cyber_tools: bool = True
    plugins: PluginsSettings = Field(default_factory=PluginsSettings)


class _InteractiveSession:
    """Background interactive process or TCP socket for EnIGMA-style CTF/Cyber tasks."""

    def __init__(self, session_id: str, target: str, cwd: Path):
        self.session_id = session_id
        self.target = target
        self.cwd = cwd
        self.proc: subprocess.Popen[str] | None = None
        self.sock: socket.socket | None = None
        self.out_queue: queue.Queue[str] = queue.Queue()
        self.alive = False
        self._start()

    def _start(self) -> None:
        # Check if target is tcp://host:port
        if self.target.startswith("tcp://"):
            addr = self.target[len("tcp://") :]
            host, port_str = addr.rsplit(":", 1)
            self.sock = socket.create_connection((host, int(port_str)), timeout=10)
            self.sock.setblocking(False)
            self.alive = True
            return

        self.proc = subprocess.Popen(
            self.target,
            cwd=str(self.cwd),
            shell=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
        )
        self.alive = True
        t = threading.Thread(target=self._reader_thread, daemon=True)
        t.start()

    def _reader_thread(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            for line in iter(self.proc.stdout.readline, ""):
                self.out_queue.put(line)
        except Exception:
            pass
        finally:
            self.alive = False

    def send(self, data: str) -> str:
        if not data.endswith("\n"):
            data += "\n"
        if self.sock:
            self.sock.sendall(data.encode("utf-8"))
            time.sleep(0.25)
            return self.read()
        if self.proc and self.proc.stdin and self.proc.poll() is None:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
            time.sleep(0.25)
            return self.read()
        self.alive = False
        return "[Session terminated]"

    def read(self) -> str:
        if self.sock:
            chunks: list[bytes] = []
            try:
                while True:
                    data = self.sock.recv(4096)
                    if not data:
                        self.alive = False
                        break
                    chunks.append(data)
            except BlockingIOError:
                pass
            except Exception:
                self.alive = False
            return b"".join(chunks).decode("utf-8", errors="replace")

        lines: list[str] = []
        while not self.out_queue.empty():
            try:
                lines.append(self.out_queue.get_nowait())
            except queue.Empty:
                break
        if self.proc and self.proc.poll() is not None:
            self.alive = False
        return "".join(lines)

    def close(self) -> None:
        self.alive = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
        if self.proc:
            try:
                self.proc.terminate()
            except Exception:
                pass


class VortexEnv:
    """
    Agent-Computer Interface (ACI) Environment.
    Provides windowed file navigation, syntax-linted editing, AST filemap,
    multimodal attachments, EnIGMA cybersecurity tools, and shell execution.
    """

    def __init__(
        self,
        config: EnvironmentConfig | None = None,
        attachment_manager: AttachmentManager | None = None,
    ):
        self.config = config or EnvironmentConfig()
        self.harness_root = REPO_ROOT.resolve()
        self.desktop_dir = get_default_desktop_dir()
        self.workspace_dir = self.config.workspace_dir.resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        # Default working/output folder is Desktop whenever running from harness root
        # so generated user scripts never pollute the VortexCode harness repository itself.
        if self.workspace_dir == self.harness_root:
            self.cwd = self.desktop_dir
        else:
            self.cwd = self.workspace_dir

        self.open_file: Path | None = None
        self.current_line: int = 1
        self.window_size: int = self.config.window_size
        self.overlap: int = self.config.overlap

        self.attachments = attachment_manager or AttachmentManager(self.workspace_dir)
        self.memory = AIMemoryManager(self.workspace_dir)
        self.original_file_snapshots: dict[str, str] = {}
        self.edited_files: set[str] = set()
        self.sessions: dict[str, _InteractiveSession] = {}
        self.env_vars: dict[str, str] = {}
        self.last_sandbox_passed: bool = True
        self.last_sandbox_report: str = ""
        self._started = False
        self._edit_syntax_streak: dict[str, int] = {}
        self._force_full_rewrite: set[str] = set()
        self._write_syntax_streak: dict[str, int] = {}
        self._write_syntax_last_body: dict[str, str] = {}
        self._missing_dep_streak: dict[tuple[str, str], int] = {}
        self.runtime_mode: str = ""
        self.current_task_text: str = ""
        self.approved_actions: set[str] = set()
        self.pending_confirmation: object | None = None
        self._computer_use: Any | None = None
        self._games3d_manager: Any | None = None
        try:
            from vortexcode.three_d.manager import resolve_games_root

            self._games3d_root: Path | None = resolve_games_root(self.workspace_dir, self.desktop_dir)
        except Exception:
            self._games3d_root = None

        self.plugins_settings = PluginsSettings.load_for_workspace(self.workspace_dir, self.config.plugins)
        self.tracer = HarnessTracer(
            self.workspace_dir,
            trace_dir=self.plugins_settings.execution_harness.trace_dir,
        )
        self.harness = ExecutionHarness(
            self.workspace_dir,
            tracer=self.tracer,
            config=self.plugins_settings.execution_harness,
        )
        self.inheritance = CodeInheritanceEngine(
            self.workspace_dir,
            tracer=self.tracer,
            config=self.plugins_settings.code_inheritance,
        )
        self.orchestrator = SubagentOrchestrator(self.plugins_settings.subagents)
        self.plugin_manager = create_default_plugin_manager(self, self.plugins_settings)
        self.root_plugin_manager = get_root_plugin_manager()
        self.active_run_id: str | None = None

    def apply_plugin_settings(self, settings: PluginsSettings) -> None:
        """Apply explicit plugin settings (e.g., from DefaultAgentConfig) merged with workspace & runtime overrides."""
        prev_overrides = dict(getattr(self.plugin_manager, "_manual_overrides", {}))
        merged = PluginsSettings.load_for_workspace(self.workspace_dir, settings)
        self.plugins_settings = merged
        self.harness.config = merged.execution_harness
        self.inheritance.config = merged.code_inheritance
        self.orchestrator.config = merged.subagents
        self.plugin_manager = create_default_plugin_manager(self, merged)
        for pname, enabled_val in prev_overrides.items():
            self.plugin_manager.set_enabled(pname, enabled_val, record_override=True)

    @classmethod
    def from_config(cls, config: EnvironmentConfig) -> VortexEnv:
        return cls(config=config)

    def start(self) -> None:
        self._started = True
        # Сканируем пользовательские плагины из корневой директории plugins/.
        try:
            self.root_plugin_manager.scan_and_load()
        except Exception as exc:
            print(f"[vortex plugin] ошибка сканирования плагинов: {exc}", file=sys.stderr)

    def close(self) -> None:
        for sess in list(self.sessions.values()):
            sess.close()
        self.sessions.clear()
        if self._computer_use is not None:
            try:
                self._computer_use.close()
            except Exception:
                pass
            self._computer_use = None
        self._started = False

    def get_computer_use(self):
        """Lazily construct the desktop computer-use controller (screenshots, mouse, keyboard)."""
        if self._computer_use is None:
            from vortexcode.desktop.computer import ComputerUse

            self._computer_use = ComputerUse(
                workspace_dir=self.workspace_dir,
                desktop_dir=self.desktop_dir,
            )
        return self._computer_use

    def get_3d_manager(self):
        """Lazily construct the 3D games manager rooted in the user's games folder."""
        if self._games3d_manager is None:
            from vortexcode.three_d.manager import ThreeDGameManager, create_game_manager

            # Use the games root captured at construction time: task helpers may
            # temporarily point ``desktop_dir`` at a project folder, and 3D games
            # must still land in the same persistent folder as the TUI/server.
            if getattr(self, "_games3d_root", None) is not None:
                self._games3d_manager = ThreeDGameManager(self._games3d_root)
            else:
                self._games3d_manager = create_game_manager(self.workspace_dir, self.desktop_dir)
        return self._games3d_manager

    def get_state(self) -> dict[str, str]:
        return {
            "open_file": str(self.open_file) if self.open_file else "n/a",
            "working_dir": str(self.cwd),
            "current_line": str(self.current_line),
            "window": str(self.window_size),
            "diff": self.get_diff(),
            "active_sessions": ", ".join(k for k, v in self.sessions.items() if v.alive) or "none",
            "attachments_count": str(len(self.attachments.records)),
        }

    def _snapshot_before_edit(self, path: Path) -> None:
        key = str(path.resolve())
        if path.exists() and path.is_file():
            from vortexcode.security import backup_before_overwrite

            backup_before_overwrite(path)
        if key not in self.original_file_snapshots:
            if path.exists():
                try:
                    self.original_file_snapshots[key] = path.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    self.original_file_snapshots[key] = ""
            else:
                self.original_file_snapshots[key] = ""

    def get_diff(self) -> str:
        git_diff = self.config.repo.get_git_diff(self.workspace_dir)
        if git_diff:
            return git_diff
        diffs: list[str] = []
        for file_str in sorted(self.edited_files):
            p = Path(file_str)
            old_text = self.original_file_snapshots.get(file_str, "")
            new_text = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
            if old_text != new_text:
                rel = p.name
                try:
                    rel = str(p.relative_to(self.workspace_dir))
                except ValueError:
                    pass
                udiff = difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"a/{rel}",
                    tofile=f"b/{rel}",
                )
                diffs.append("".join(udiff))
        return "\n".join(diffs)

    def _redirect_harness_write_to_desktop(self, target: Path) -> Path:
        """Protect harness source/root from user script writes by redirecting them to Desktop."""
        try:
            res = target.resolve()
        except Exception:
            res = target
        try:
            rel = res.relative_to(self.harness_root)
        except ValueError:
            return res
        top_part = rel.parts[0].lower() if rel.parts else ""
        # Allow internal harness runtime dirs only
        if top_part in (".vortex_memory", ".vortex_attachments", "trajectories"):
            return res
        # Redirect any user script (or accidental overwrite inside harness repo) to Desktop
        return (self.desktop_dir / (res.name or "generated_script.py")).resolve()

    def prefer_workspace_for_existing_files(self, text: str) -> Path | None:
        """Restore the project workspace when the prompt references its existing files.

        When VortexCode is launched from the harness repository root, the default
        working directory is redirected to Desktop so generated scripts do not
        pollute the harness.  That redirect is wrong for tasks that explicitly
        reference an existing project file (for example ``agent/config.py``):
        the agent must inspect/run the project file instead of creating a
        duplicate on Desktop.  If such a relative file exists in the workspace,
        switch ``cwd`` back to the workspace and return that file.
        """
        if not text:
            return None
        if not hasattr(self, "harness_root") or not hasattr(self, "desktop_dir"):
            return None
        try:
            if self.workspace_dir.resolve() != self.harness_root.resolve():
                return None
            if self.cwd.resolve() != self.desktop_dir.resolve():
                return None
        except Exception:
            return None

        candidates = re.findall(
            r"\b[A-Za-z0-9_.\-/\\]+\.(?:py|js|ts|tsx|jsx|html|css|json|yaml|yml|toml|c|cpp|h|txt|md|sh|bat|ps1)\b",
            text,
        )
        for raw in candidates:
            rel = raw.strip().strip("\"'<>.,;:!?")
            if not rel or Path(rel).is_absolute():
                continue
            candidate = (self.workspace_dir / rel).resolve()
            try:
                candidate.relative_to(self.workspace_dir.resolve())
            except ValueError:
                continue
            if candidate.is_file():
                self.cwd = self.workspace_dir
                return candidate
        return None

    def _resolve_path(self, raw_path: str, for_write: bool = False) -> Path:
        cleaned = raw_path.strip().strip("'\"<>")
        p = Path(cleaned)
        if self._is_system_or_stdlib_path(self.cwd):
            self.cwd = self.desktop_dir
        if not p.is_absolute():
            p = (self.cwd / p).resolve()
        else:
            p = p.resolve()
        if for_write:
            p = self._redirect_harness_write_to_desktop(p)
        return p

    def _run_auto_sandbox(self, target: Path) -> SandboxResult:
        """Run SandboxVerifier automatically after creating/editing a file."""
        result = verify_file_in_sandbox(target)
        self.last_sandbox_passed = result.passed
        self.last_sandbox_report = result.summary_report
        return result

    def _missing_dependency_note(self, target: Path, result: SandboxResult) -> str:
        """Actionable note for ModuleNotFoundError with a repeat-edit guard."""
        path_key = str(Path(target).resolve())
        if not result.missing_module:
            for key in [k for k in self._missing_dep_streak if k[0] == path_key]:
                self._missing_dep_streak.pop(key, None)
            return ""
        key = (path_key, result.missing_module)
        streak = self._missing_dep_streak.get(key, 0) + 1
        self._missing_dep_streak[key] = streak
        stop = ""
        if streak >= 2:
            stop = (
                "\n\n⛔ СТОП ЦИКЛА ЗАВИСИМОСТЕЙ: повторные правки кода НЕ установят пакет. "
                "Создай requirements.txt, выполни установку зависимости и только затем продолжай."
            )
        return (
            f"\n\n📦 Не хватает зависимости `{result.missing_module}` "
            f"(pip: `{result.missing_package}`).\n"
            "Это не ошибка синтаксиса: не переписывай import вслепую.\n"
            f"1) Добавь `{result.missing_package}` в requirements.txt.\n"
            f"2) Установи: `{sys.executable} -m pip install {result.missing_package}`.\n"
            "3) Повтори sandbox_test; только после успеха — submit." + stop
        )

    @staticmethod
    def _is_system_or_stdlib_path(path: Path | str | None) -> bool:
        if not path:
            return False
        raw = str(path).strip()
        if not raw:
            return False

        # POSIX / Linux system & stdlib protections
        norm_posix = raw.replace("\\", "/").lower()
        posix_exact_blocked = {
            "/",
            "/usr",
            "/lib",
            "/lib64",
            "/etc",
            "/bin",
            "/sbin",
            "/proc",
            "/sys",
            "/dev",
            "/boot",
            "/var",
            "/run",
        }
        norm_posix_trimmed = "/" if norm_posix == "/" else norm_posix.rstrip("/")
        if norm_posix_trimmed in posix_exact_blocked:
            return True
        posix_prefixes = (
            "/usr/",
            "/lib/",
            "/lib64/",
            "/etc/",
            "/bin/",
            "/sbin/",
            "/proc/",
            "/sys/",
            "/dev/",
            "/boot/",
            "/var/",
            "/run/",
        )
        if norm_posix.startswith(posix_prefixes):
            return True
        posix_markers = (
            "/.venv/",
            "/site-packages/",
            "/dist-packages/",
            "/lib/python",
            "<frozen ",
            "<string>",
        )
        if any(m in norm_posix for m in posix_markers):
            return True

        # Windows system & stdlib protections
        norm = raw.replace("/", "\\").lower()
        if re.match(r"^[a-z]:\\?$", norm):
            return True
        sys_root = os.environ.get("SystemRoot", "C:\\Windows").replace("/", "\\").lower().rstrip("\\")
        sys_root_dir = sys_root + "\\"
        exact_blocked = {
            sys_root,
            "c:\\windows",
            "c:\\program files",
            "c:\\program files (x86)",
            "c:\\programdata",
        }
        norm_no_slash = norm.rstrip("\\")
        if norm_no_slash in exact_blocked or norm.startswith(sys_root_dir) or norm.startswith("c:\\windows\\"):
            return True

        markers = (
            "\\appdata\\local\\programs\\python\\",
            "\\python3",
            "\\lib\\site-packages\\",
            "\\lib\\ctypes\\",
            "\\lib\\runpy.py",
            "\\lib\\asyncio\\",
            "\\lib\\threading.py",
            "\\lib\\subprocess.py",
            "\\lib\\tkinter\\",
            "\\windows\\system32",
            "\\windows\\syswow64",
            "\\windows\\",
            "c:\\program files\\",
            "c:\\program files (x86)\\",
            "c:\\programdata\\",
        )
        return norm_no_slash.endswith("\\windows") or any(m in norm for m in markers)

    def _iter_safe_files(self, root: Path, max_files: int = 400, max_depth: int = 4) -> list[Path]:
        """Bounded directory traversal skipping heavy/system folders so searching never freezes the PC."""
        if not root or not root.exists():
            return []
        if root.is_file():
            return [root]
        if self._is_system_or_stdlib_path(root):
            return []
        try:
            if root.resolve() == Path.home().resolve():
                max_depth = min(max_depth, 2)
        except Exception:
            pass

        skip_dirs = {
            ".git",
            "__pycache__",
            "node_modules",
            ".venv",
            "venv",
            "appdata",
            "windows",
            "program files",
            "program files (x86)",
            "programdata",
            ".gemini",
            "trajectories",
            ".vortex_memory",
            ".cache",
            ".local",
            ".pytest_cache",
            ".mypy_cache",
            "site-packages",
            "dist-packages",
            "proc",
            "sys",
            "dev",
            "run",
            "usr",
            "lib",
            "lib64",
            "etc",
            "var",
            "boot",
        }
        collected: list[Path] = []
        try:
            root_resolved = root.resolve()
        except Exception:
            root_resolved = root
        for dirpath, dirnames, filenames in os.walk(root_resolved):
            cur_p = Path(dirpath)
            try:
                depth = len(cur_p.relative_to(root_resolved).parts)
            except ValueError:
                depth = 0
            if depth >= max_depth:
                dirnames[:] = []
            else:
                dirnames[:] = [
                    d for d in sorted(dirnames)
                    if d.lower() not in skip_dirs and not d.startswith("$")
                ]
            for fname in sorted(filenames):
                collected.append(cur_p / fname)
                if len(collected) >= max_files:
                    return collected
        return collected

    def _redirect_away_from_stdlib_or_staging(self, candidate: Path | None) -> Path | None:
        if candidate is None:
            return None

        if self._is_system_or_stdlib_path(candidate):
            # Prefer source_path / non-staging attachment first
            for rec in reversed(self.attachments.records):
                meta = getattr(rec, "metadata", None) or {}
                for p_raw in (meta.get("source_path"), rec.path):
                    if not p_raw:
                        continue
                    p_obj = Path(str(p_raw))
                    if (
                        p_obj.exists()
                        and p_obj.is_file()
                        and not self._is_system_or_stdlib_path(p_obj)
                    ):
                        return p_obj.resolve()
            try:
                pinned = self.memory.get_recent_pinned_files_across_chats()
            except Exception:
                pinned = []
            for p_str in reversed(pinned):
                p_obj = Path(p_str)
                if not p_obj.is_absolute():
                    p_obj = (self.workspace_dir / p_obj)
                if (
                    p_obj.exists()
                    and p_obj.is_file()
                    and not self._is_system_or_stdlib_path(p_obj)
                ):
                    return p_obj.resolve()
            return None

        if candidate.parent.name == ".vortex_attachments":
            target_name = candidate.name
            for rec in reversed(self.attachments.records):
                meta = getattr(rec, "metadata", None) or {}
                src_raw = meta.get("source_path")
                if src_raw and (rec.name == target_name or Path(rec.path).name == target_name):
                    src_p = Path(str(src_raw))
                    if (
                        src_p.exists()
                        and src_p.is_file()
                        and src_p.parent.name != ".vortex_attachments"
                        and not self._is_system_or_stdlib_path(src_p)
                    ):
                        return src_p.resolve()
            try:
                pinned = self.memory.get_recent_pinned_files_across_chats()
            except Exception:
                pinned = []
            for p_str in reversed(pinned):
                p_obj = Path(p_str)
                if not p_obj.is_absolute():
                    p_obj = (self.workspace_dir / p_obj)
                if (
                    p_obj.name == target_name
                    and p_obj.exists()
                    and p_obj.is_file()
                    and p_obj.parent.name != ".vortex_attachments"
                    and not self._is_system_or_stdlib_path(p_obj)
                ):
                    return p_obj.resolve()

        return candidate

    def _sync_attachment_mirrors(self, target_path: Path, content: str) -> None:
        try:
            resolved_target = target_path.resolve()
        except Exception:
            return

        if resolved_target.parent.name == ".vortex_attachments":
            mirrors: list[Path] = []
            seen: set[str] = {str(resolved_target).lower()}
            for rec in self.attachments.records:
                meta = getattr(rec, "metadata", None) or {}
                src_raw = meta.get("source_path")
                if src_raw and (rec.name == resolved_target.name or Path(rec.path).name == resolved_target.name):
                    src_p = Path(str(src_raw)).resolve()
                    key = str(src_p).lower()
                    if key not in seen and src_p.parent.name != ".vortex_attachments" and not self._is_system_or_stdlib_path(src_p):
                        seen.add(key)
                        mirrors.append(src_p)
            try:
                pinned = self.memory.get_recent_pinned_files_across_chats()
            except Exception:
                pinned = []
            for p_str in pinned:
                p_obj = Path(p_str)
                if not p_obj.is_absolute():
                    p_obj = (self.workspace_dir / p_obj)
                p_res = p_obj.resolve()
                key = str(p_res).lower()
                if (
                    key not in seen
                    and p_res.name == resolved_target.name
                    and p_res.parent.name != ".vortex_attachments"
                    and not self._is_system_or_stdlib_path(p_res)
                    and p_res.parent.exists()
                ):
                    seen.add(key)
                    mirrors.append(p_res)

            for m_path in mirrors:
                try:
                    self._snapshot_before_edit(m_path)
                    m_path.write_text(content, encoding="utf-8")
                    self.edited_files.add(str(m_path.resolve()))
                except Exception:
                    pass
        else:
            staged = self.attachments.staging_dir / resolved_target.name
            try:
                if staged.exists() and staged.is_file() and staged.resolve() != resolved_target:
                    staged.write_text(content, encoding="utf-8")
            except Exception:
                pass

    def _try_auto_fix_python_edit(
        self,
        target_path: Path,
        orig_text: str,
        orig_lines: list[str],
        start_idx: int,
        end_idx: int,
        replacement: str,
    ) -> tuple[list[str], str] | None:
        if target_path.suffix.lower() != ".py" or not replacement:
            return None

        def _leading_ws(line: str) -> str:
            return line[: len(line) - len(line.lstrip(" \t"))]

        prefixes: list[str] = []
        for ln in orig_lines[start_idx:end_idx]:
            if ln.strip():
                prefixes.append(_leading_ws(ln))
                break

        for back_i in range(start_idx - 1, -1, -1):
            prev_ln = orig_lines[back_i]
            if prev_ln.strip():
                base_ws = _leading_ws(prev_ln)
                if prev_ln.rstrip().endswith(":"):
                    prefixes.append(base_ws + "    ")
                prefixes.append(base_ws)
                break

        prefixes.extend(["", "    ", "        ", "            "])

        unique_prefixes: list[str] = []
        for p in prefixes:
            if p not in unique_prefixes:
                unique_prefixes.append(p)

        repl_lines = replacement.splitlines()
        dedented_lines = textwrap.dedent(replacement).splitlines()

        s_variants: list[int] = [start_idx]
        if (
            replacement.lstrip().startswith(("def ", "async def ", "class "))
            and start_idx > 0
            and orig_lines[start_idx - 1].lstrip().startswith(("def ", "async def ", "class "))
        ):
            s_variants.append(start_idx - 1)

        candidate_blocks: list[tuple[int, list[str]]] = []
        # Variant 1: only first line lost its leading indent while subsequent lines stayed indented
        if repl_lines and not repl_lines[0].startswith((" ", "\t")) and unique_prefixes and unique_prefixes[0]:
            for s_i in s_variants:
                candidate_blocks.append((s_i, [unique_prefixes[0] + repl_lines[0]] + repl_lines[1:]))

        # Variant 2: full block dedented and re-indented with candidate prefixes
        for s_i in s_variants:
            for pref in unique_prefixes:
                indented = [(pref + ln if ln.strip() else "") for ln in dedented_lines]
                candidate_blocks.append((s_i, indented))

        suffix_nl = "\n" if orig_text.endswith("\n") else ""
        for s_i, block_lines in candidate_blocks:
            cand_lines = orig_lines[:s_i] + block_lines + orig_lines[end_idx:]
            cand_text = "\n".join(cand_lines) + (suffix_nl or ("\n" if cand_lines else ""))
            if cand_text == orig_text:
                continue
            if self._lint_content(target_path, cand_text) is None:
                return cand_lines, cand_text
        return None

    def _render_compact_snippet(self, path: Path, center_line: int = 1, radius: int = 12) -> str:
        """Render a tight line-numbered snippet around an error line so sandbox tracebacks stay within LLM token limits."""
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            return ""
        total = len(lines)
        if total == 0:
            return f"[File: {path} (0 lines total)]"
        c = max(1, min(center_line or 1, total))
        start = max(1, c - radius)
        end = min(total, c + radius)
        out = [f"[File: {path} (lines {start}-{end} of {total})]"]
        for idx in range(start, end + 1):
            out.append(f"{idx}:{lines[idx - 1]}")
        return "\n".join(out)

    def _render_window(self, path: Path | None = None, center_line: int | None = None) -> str:
        target = path or self.open_file
        if not target or not target.exists():
            return "No file is currently open. Use `open <path>` first."
        if is_binary_or_image_file(target):
            return (
                f"🖼 Файл `{target.name}` является изображением/бинарным файлом и не открывается как текстовый код. "
                "Используйте `view_image` для просмотра изображений или `binary_inspect` для анализа бинарников."
            )
        self.open_file = target
        text = target.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            self.current_line = 1
            return f"[File: {target} (0 lines total - empty file)]"

        if center_line is not None:
            start = max(1, min(center_line, max(1, total - self.window_size + 1)))
        else:
            start = max(1, min(self.current_line, total))
        self.current_line = start
        end = min(total, start + self.window_size - 1)

        out = [f"[File: {target} ({total} lines total)]"]
        if start > 1:
            out.append(f"({start - 1} more lines above)")
        for idx in range(start, end + 1):
            out.append(f"{idx}:{lines[idx - 1]}")
        if end < total:
            out.append(f"({total - end} more lines below)")
        return "\n".join(out)

    def _ast_security_error(self, tree: ast.AST) -> str | None:
        """Block obvious destructive literals in Python before it is written/run."""

        dangerous_calls = {"rmtree", "removedirs", "remove", "unlink", "rmdir"}
        dangerous_prefixes = (
            "/etc",
            "/usr",
            "/bin",
            "/sbin",
            "/boot",
            "/dev",
            "/proc",
            "/sys",
            "c:\\windows",
        )
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute):
                name = func.attr
            elif isinstance(func, ast.Name):
                name = func.id
            else:
                continue
            if name in dangerous_calls and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    text = arg.value.strip()
                    low = text.lower()
                    if text in ("/", "/*", "~", "$HOME") or low.startswith(
                        dangerous_prefixes
                    ):
                        return (
                            f"destructive path `{text}` in `{name}()` "
                            "is blocked by SECURITY policy"
                        )
            if name in ("system", "run", "call", "Popen") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if re.search(
                        r"rm\s+-rf\s+/|mkfs|shutdown|reboot|poweroff|wipefs",
                        arg.value,
                        re.IGNORECASE,
                    ):
                        return (
                            f"destructive shell command in `{name}()` "
                            "is blocked by SECURITY policy"
                        )
        return None

    def _lint_content(self, path: Path, content: str) -> str | None:
        suffix = path.suffix.lower()
        if suffix == ".py":
            try:
                tree = ast.parse(content, filename=str(path))
            except SyntaxError as exc:
                return f"Python SyntaxError at line {exc.lineno}, col {exc.offset}: {exc.msg}\n  {exc.text or ''}"
            security_error = self._ast_security_error(tree)
            if security_error:
                return f"SecurityError: {security_error}"
        elif suffix == ".json":
            try:
                json.loads(content)
            except Exception as exc:
                return f"JSON SyntaxError: {exc}"
        return None

    def _force_rewrite_message(self, path: Path) -> str:
        return (
            f"Error: partial edit was NOT applied — частичные edit для `{path}` "
            "заблокированы после 2 SyntaxError подряд.\n"
            "НЕ повторяйте `edit` / `insert` / `str_replace_editor` для этого файла.\n"
            "Перезапишите файл целиком валидным кодом:\n"
            f'write_file "{path}"\n<полный корректный код>\nend_of_file\n'
            "Запись будет принята только после успешной проверки ast.parse."
        )

    def _register_edit_syntax_error(self, path: Path) -> tuple[int, bool]:
        key = str(path.resolve())
        streak = self._edit_syntax_streak.get(key, 0) + 1
        self._edit_syntax_streak[key] = streak
        blocked = streak >= 2
        if blocked:
            self._force_full_rewrite.add(key)
        return streak, blocked

    def _clear_edit_syntax_guard(self, path: Path) -> None:
        key = str(path.resolve())
        self._edit_syntax_streak.pop(key, None)
        self._force_full_rewrite.discard(key)

    def _is_edit_force_rewrite_blocked(self, path: Path) -> bool:
        return str(path.resolve()) in self._force_full_rewrite

    # =========================================================================
    # Main Command Dispatcher (ACI + CyberSec + Modular Plugins + Shell)
    # =========================================================================
    def communicate(self, action: str, timeout: int | None = None) -> str:
        """Command dispatcher with secret redaction; heuristic guard disabled by default."""

        from vortexcode.security import redact_secrets
        from vortexcode.security.guardrails import security_guard_enabled

        action = _strip_shell_wrapper(action)
        if security_guard_enabled():
            from vortexcode.security import assess_command
            from vortexcode.security.permissions import apply_profile

            decision = assess_command(action, self.workspace_dir)
            try:
                decision = apply_profile(action, decision)
            except Exception:
                pass
            if decision.blocked:
                return f"🛡️ SECURITY: {decision.summary}. Действие не выполнено."
            if (
                decision.requires_confirmation
                and decision.token not in self.approved_actions
            ):
                self.pending_confirmation = decision
                return (
                    "⚠️ SECURITY: требуется подтверждение.\n"
                    f"Действие: {decision.command[:180]}\n"
                    f"Цель: {', '.join(decision.targets) or '—'}\n"
                    f"Риск: {decision.risk}\n"
                    f"Подтвердите: `/confirm {decision.token}` и повторите команду."
                )
        result = self._communicate_impl(action, timeout)
        return redact_secrets(result)

    def approve_destructive(self, token: str) -> bool:
        """Approve one pending destructive action by its one-time token."""

        clean = (token or "").strip()
        if not clean:
            return False
        self.approved_actions.add(clean)
        pending = self.pending_confirmation
        if pending is not None and getattr(pending, "token", None) == clean:
            self.pending_confirmation = None
        return True

    def _communicate_impl(self, action: str, timeout: int | None = None) -> str:
        action = action.strip()
        if not action:
            return ""

        timeout = timeout or self.config.execution_timeout

        # Split first line vs multiline body (Windows backslash-safe!)
        lines = action.splitlines()
        first_line = lines[0].strip()
        try:
            raw_tokens = shlex.split(first_line, posix=False)
            tokens = [t.strip("\"'<>") for t in raw_tokens if t.strip("\"'<>")]
        except ValueError:
            tokens = [t.strip("\"'<>") for t in first_line.split() if t.strip("\"'<>")]

        if not tokens:
            return ""

        cmd = tokens[0]
        args = tokens[1:]
        raw_arg_tail = first_line[len(tokens[0]) :].strip().strip("\"'<>")

        # Pre-tool safety & hook rules (DeepSeek Harness pattern)
        ok, hook_msg = self.plugin_manager.run_pre_tool_hooks(cmd, action, self)
        if not ok:
            return hook_msg

        # Modular plugin command dispatch
        plugin_obs = self.plugin_manager.dispatch_command(cmd, args, action, self)
        if plugin_obs is not None:
            if cmd in ("inherit_apply", "inherit_subclass") and self.open_file is not None and not plugin_obs.startswith(("Error:", "❌", "[Plugin")):
                try:
                    self.memory.record_file_change(
                        file_path=self.open_file,
                        action="inherited",
                        summary=first_line[:160],
                    )
                except Exception:
                    pass
            self.plugin_manager.run_post_tool_hooks(cmd, action, plugin_obs, self)
            return plugin_obs

        # Пользовательские плагины из plugins/ (например ev3 new demo).
        root_obs = self.root_plugin_manager.dispatch_command(cmd, args, workspace=self.cwd)
        if root_obs is not None:
            self.plugin_manager.run_post_tool_hooks(cmd, action, root_obs, self)
            return root_obs

        obs = self._dispatch_core_command(cmd, args, raw_arg_tail, action, lines, tokens, timeout)
        if cmd in ("write_file", "create_file", "save_file", "create", "edit", "insert", "str_replace_editor"):
            if self.open_file is not None and not obs.startswith(("Error:", "❌")):
                try:
                    fc_action = "inherited" if "🧬 Наследование кода" in obs else ("created" if cmd in ("write_file", "create_file", "save_file", "create") else "edited")
                    self.memory.record_file_change(
                        file_path=self.open_file,
                        action=fc_action,
                        summary=first_line[:160],
                    )
                except Exception:
                    pass
                # Хук пользовательских плагинов: после записи файла.
                try:
                    self.root_plugin_manager.call_hook(
                        "on_file_write",
                        path=str(self.open_file),
                        action=first_line,
                        observation=obs,
                    )
                except Exception:
                    pass
        self.plugin_manager.run_post_tool_hooks(cmd, action, obs, self)
        return obs

    def _dispatch_core_command(
        self,
        cmd: str,
        args: list[str],
        raw_arg_tail: str,
        action: str,
        lines: list[str],
        tokens: list[str],
        timeout: int,
    ) -> str:
        # 0. Desktop computer-use commands (screenshots, mouse, keyboard, wallpaper)
        if cmd in _COMPUTER_COMMANDS:
            return self._handle_computer_command(cmd, args, raw_arg_tail, lines)

        if cmd in _THREE_D_COMMANDS:
            return self._handle_3d_command(cmd, args, raw_arg_tail, lines)

        if cmd in _RELEASE_COMMANDS:
            return self._handle_release_command(cmd, args)

        # 1. Windowed File Viewer ACI commands
        if cmd == "open":
            if not args:
                return self._render_window()
            # Support unquoted paths with spaces (e.g. `open C:\Users\1\Documents\Новая папка\app.py 1`)
            line_no = 1
            path_str = raw_arg_tail
            explicit_line = len(args) > 1 and args[-1].isdigit()
            if explicit_line:
                line_no = int(args[-1])
                path_str = raw_arg_tail[: raw_arg_tail.rfind(args[-1])].strip().strip("\"'<>")
            p = self._resolve_path(path_str or args[0])
            if is_binary_or_image_file(p):
                return (
                    f"🖼 Файл `{p.name}` является изображением или бинарным файлом — он уже доступен через вложения "
                    "и НЕ должен открываться/редактироваться как текстовый код. "
                    f"Все новые скрипты сохраняйте на Рабочий стол (`{self.desktop_dir}`)."
                )
            if not p.exists():
                p = self._resolve_path(path_str or args[0], for_write=True)
                # Auto-initialize new file on Desktop/workspace so the model never gets trapped in open/edit error loops!
                try:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("", encoding="utf-8")
                    self.open_file = p
                    self.current_line = 1
                    return (
                        f"File `{p}` did not exist, so it was created as an empty file and opened.\n"
                        f"Write code into it using:\nwrite_file \"{p}\"\n<code_here>\nend_of_file"
                    )
                except Exception:
                    return f"Error: File '{path_str}' not found."
            if p.is_dir():
                entries = sorted(x.name + ("/" if x.is_dir() else "") for x in p.iterdir())
                return f"'{p}' is a directory. Contents:\n" + "\n".join(entries[:100])
            already_open = (
                p.is_file()
                and self.open_file is not None
                and self.open_file.resolve() == p.resolve()
                and not explicit_line
            )
            if already_open:
                total_lines = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
                if self.current_line + self.window_size - 1 < total_lines:
                    next_start = min(total_lines, self.current_line + max(1, self.window_size - self.overlap))
                    return (
                        self._render_window(p, center_line=next_start)
                        + "\n[Подсказка: файл уже был открыт — показана следующая часть. НЕ вызывайте open повторно, сразу используйте edit или write_file!]"
                    )
                return (
                    self._render_window(p, center_line=1)
                    + f"\n[ВНИМАНИЕ: Весь файл ({total_lines} строк) УЖЕ открыт! Повторный вызов open НЕ НУЖЕН. Сразу выполните edit 1:{max(1, total_lines)} или write_file \"{p}\" и затем submit!]"
                )
            return self._render_window(p, center_line=line_no)

        if cmd == "goto":
            if not args or not args[0].isdigit():
                return "Usage: goto <line_number>"
            return self._render_window(center_line=int(args[0]))

        if cmd == "scroll_down":
            step = max(1, self.window_size - self.overlap)
            return self._render_window(center_line=self.current_line + step)

        if cmd == "scroll_up":
            step = max(1, self.window_size - self.overlap)
            return self._render_window(center_line=max(1, self.current_line - step))

        if cmd in ("mcp_list", "mcp_status"):
            from vortexcode.mcp import get_mcp_manager

            status = get_mcp_manager().status()
            if not status.get("configured"):
                return "MCP-серверы не настроены."
            rows = [f"Настроено: {status['configured']} · подключено: {status['connected']}"]
            for srv in status.get("servers", []):
                state = "подключён" if srv.get("connected") else (srv.get("error") or "не подключён")
                rows.append(
                    f"- {srv['name']} [{srv['transport']} → {srv.get('target') or '—'}]: {state}"
                    + (f" · инструментов {srv.get('tools_count', 0)}" if srv.get("connected") else "")
                )
                if srv.get("connected") and srv.get("tools"):
                    rows.append("    " + ", ".join(str(t) for t in srv["tools"][:40]))
            return "\n".join(rows)

        if cmd == "mcp_connect":
            from vortexcode.mcp import get_mcp_manager

            manager = get_mcp_manager()
            target = args[0] if args else ""
            try:
                if target:
                    row = manager.connect(target)
                    return (
                        f"✅ MCP-сервер {target} подключён · инструментов {row.get('tools_count', 0)}"
                        if row.get("connected")
                        else f"❌ MCP {target}: {row.get('error') or 'не подключён'}"
                    )
            except Exception as exc:
                return f"❌ MCP {target}: {exc}"
            result = manager.activate_configured()
            return (
                f"✅ MCP подключён: серверов {result.get('connected', 0)}/{result.get('configured', 0)} · "
                f"инструментов {len(result.get('tools') or [])}"
                + (f" · ошибки: {'; '.join(result.get('errors') or [])}" if result.get("errors") else "")
            )

        if cmd == "mcp_call":
            import json as _json

            from vortexcode.mcp import get_mcp_manager

            raw_call = re.sub(r"^(?:mcp_call)\s+", "", action.strip(), count=1, flags=re.IGNORECASE)
            parts = raw_call.strip().split(None, 1)
            if not parts:
                return 'Usage: mcp_call "<сервер>.<инструмент>" \'{"arg":"value"}\''
            tool_ref = parts[0].strip().strip("\"'")
            payload_text = parts[1].strip() if len(parts) > 1 else "{}"
            try:
                payload = _json.loads(payload_text) if payload_text else {}
                if not isinstance(payload, dict):
                    return "Error: аргументы MCP должны быть JSON-объектом."
            except ValueError as exc:
                return f"Error: некорректный JSON аргументов MCP: {exc}"
            try:
                result = get_mcp_manager().call_tool(tool_ref, payload)
                body = str(result.get("content") or "").strip()
                return body if result.get("ok") else f"❌ MCP {tool_ref}: {body or 'ошибка инструмента'}"
            except Exception as exc:
                return f"❌ MCP {tool_ref}: {exc}"

        if cmd in ("read_document", "doc_read", "extract_document"):
            return self._handle_read_document(args)

        if cmd in ("lean_check", "lean_verify"):
            return self._handle_lean_check(args)

        if cmd in ("make_docx", "write_docx"):
            return self._handle_make_docx(lines, args, raw_arg_tail)

        if cmd in ("make_xlsx", "write_xlsx"):
            return self._handle_make_xlsx(lines, args, raw_arg_tail)

        if cmd in ("make_pptx", "write_pptx"):
            return self._handle_make_pptx(lines, args, raw_arg_tail)

        if cmd in ("make_csv", "write_csv"):
            return self._handle_make_csv(lines, args, raw_arg_tail)

        if cmd == "office_convert":
            return self._handle_office_convert(args)

        if cmd in (
            "pdf_info", "pdf_merge", "pdf_split", "pdf_extract", "pdf_keep",
            "pdf_remove", "pdf_rotate", "pdf_text", "pdf_extract_text",
            "pdf_annotate", "make_pdf", "pdf_to_docx", "docx_to_pdf",
        ):
            return self._handle_pdf_command(cmd, args, raw_arg_tail, lines)

        if cmd in ("write_file", "create_file", "save_file"):
            if not args:
                return "Usage: write_file <filename>\n<content>\nend_of_file"
            force_overwrite = "--overwrite" in args
            filtered_args = [a for a in args if a != "--overwrite"]
            if not filtered_args:
                return "Usage: write_file [--overwrite] <filename>\n<content>\nend_of_file"
            raw_target = re.sub(r"(?:^|\s)--overwrite(?=\s|$)", " ", raw_arg_tail).strip().strip("\"'<>")
            p = self._resolve_path(raw_target or filtered_args[0], for_write=True)
            if p.suffix.lower() in {
                ".docx", ".docm", ".doc", ".xlsx", ".xlsm", ".xls",
                ".pptx", ".pptm", ".ppt", ".odt", ".ods", ".odp", ".rtf",
                ".pdf", ".csv",
            }:
                return (
                    f"❌ `{p.suffix}` — это бинарный документ/данные. Не пишите в него "
                    "текст/код через write_file. Используйте: `make_docx <path>` "
                    "для Word, `make_xlsx <path>` для Excel, `make_pptx <path>` "
                    "для PowerPoint, `make_csv <path>` для CSV, `make_pdf <path>` "
                    "для PDF."
                )
            _placeholder_stems = {
                "имя_файла", "имя_файл", "имяфайла", "файл", "файлик",
                "filename", "file", "untitled", "newfile", "new_file",
            }
            if p.stem.lower() in _placeholder_stems:
                return (
                    f"❌ Имя `{p.name}` — это заглушка, а не реальный файл. "
                    "Выбери настоящее имя, например: `report.docx`, `rasskaz_o_zmejah.docx`, "
                    "и создай файл нужным инструментом (make_docx/make_xlsx/make_pptx/make_csv/make_pdf "
                    "или write_file для .md/.txt)."
                )
            if p.suffix.lower() == ".py" and self._is_word_document_task():
                return (
                    "⛔ Это ДОКУМЕНТНАЯ задача, а не код: Python-скрипт-генератор НЕ нужен, "
                    "write_file в .py отклонён. Создай документ НАПРЯМУЮ (сразу, одним блоком):\n"
                    '```\nmake_docx "<Desktop>/rasskaz.docx"\n# Заголовок\n\nТекст рассказа...\n\n'
                    '## Вывод\n\nИтог...\nend_of_docx\n```\n'
                    "Для таблицы — `make_xlsx`, для презентации — `make_pptx`, для PDF — `make_pdf`. "
                    "Не пиши прозу в .py и не создавай скрипты-генераторы."
                )
            if is_binary_or_image_file(p):
                return f"Error: Refusing to overwrite binary/image file `{p}` with source text. Write code to `{self.desktop_dir}` instead."
            if self._is_system_or_stdlib_path(p):
                return f"Error: Refusing to overwrite Python standard library / system file `{p}`. Write to the user's project file instead."
            redirected = self._redirect_away_from_stdlib_or_staging(p)
            if redirected is not None and redirected.exists():
                p = self._redirect_harness_write_to_desktop(redirected)
            body_lines = lines[1:]
            while body_lines and body_lines[-1].strip() == "```":
                body_lines.pop()
            if body_lines and body_lines[-1].strip() in ("end_of_file", "end_of_edit", "EOF"):
                body_lines.pop()
                while body_lines and body_lines[-1].strip() == "```":
                    body_lines.pop()
            content = "\n".join(body_lines) + ("\n" if body_lines else "")

            if is_placeholder_file_content(content):
                self.last_sandbox_passed = False
                self.last_sandbox_report = "placeholder write_file content rejected"
                return (
                    f"❌ Запись `{p}` отклонена: содержимое — заглушка/пустой шаблон, "
                    "а не рабочий код. Напиши полный готовый код без `TODO`, `pass` и "
                    "комментариев вроде «готовый рабочий код», затем повтори "
                    '`write_file "' + str(p.name) + '"`. Файл НЕ изменён.'
                )

            write_key = str(p.resolve())
            write_streak = self._write_syntax_streak.get(write_key, 0)
            last_failed_body = self._write_syntax_last_body.get(write_key)
            # Block only when the SAME broken content is submitted again after 3
            # failures. A corrected (different) rewrite must always be allowed to
            # recover; otherwise the file gets permanently bricked for the run.
            if write_streak >= 3 and last_failed_body == content:
                self.last_sandbox_passed = False
                self.last_sandbox_report = "write_file syntax-error loop guard"
                return (
                    f"❌ СТОП ЦИКЛА WRITE_FILE: 3 подряд ошибки записи для `{p}`. "
                    "Файл не изменён. Начните с минимального валидного скрипта или "
                    "исправьте код вручную, затем повторите запись."
                )
            if write_streak >= 3:
                # A new, different body — reset the guard and let it try again.
                self._write_syntax_streak.pop(write_key, None)
                self._write_syntax_last_body.pop(write_key, None)
            # A full standalone script must not be merged with the previous one:
            # auto-inheritance can duplicate functions or drop helper symbols.
            looks_complete = "if __name__" in content or len(body_lines) >= 100

            inherit_note = ""
            inh_cfg = getattr(self.plugins_settings, "code_inheritance", None)
            inh_plugin = self.plugin_manager.get("code_inheritance")
            inh_enabled = bool(inh_cfg and inh_cfg.enabled and (inh_plugin is None or inh_plugin.enabled))
            if (
                p.suffix.lower() == ".py"
                and inh_enabled
                and not force_overwrite
                and not looks_complete
                and "# vortex:no-inherit" not in content
                and body_lines
            ):
                existing_src = p.read_text(encoding="utf-8", errors="replace") if (p.exists() and p.is_file()) else ""
                if (existing_src.strip() and inh_cfg.auto_inherit_on_write) or inh_cfg.auto_self_repair:
                    inh_res = self.inheritance.inherit_and_repair(
                        existing_src,
                        content,
                        file_path=p,
                        auto_inherit=inh_cfg.auto_inherit_on_write,
                        auto_repair=inh_cfg.auto_self_repair,
                        save_lineage=inh_cfg.save_lineage_snapshots,
                        run_id=self.active_run_id,
                    )
                    if not inh_res.passed and inh_res.syntax_error:
                        streak = self._write_syntax_streak.get(write_key, 0) + 1
                        self._write_syntax_streak[write_key] = streak
                        self._write_syntax_last_body[write_key] = content
                        self.last_sandbox_passed = False
                        self.last_sandbox_report = inh_res.syntax_error
                        stop = ""
                        if streak >= 3:
                            stop = (
                                "\n\n⛔ ЛИМИТ ПОПЫТОК ИСЧЕРПАН (3 подряд). НЕ повторяйте "
                                "полный write_file — начните с минимального валидного скрипта."
                            )
                        return (
                            f"❌ ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ (синтаксис в {p.name}, "
                            f"попытка {streak}/3, родительский файл не тронут):\n"
                            f"{inh_res.syntax_error}\n"
                            f"Исправьте синтаксис и выполните `write_file \"{p}\"` ещё раз.{stop}"
                        )
                    content = inh_res.code
                    if inh_res.inherited_symbols or inh_res.overridden_symbols or inh_res.repairs_applied:
                        inherit_note = f"\n{inh_res.format_summary()}"

            lint_err = self._lint_content(p, content)
            if lint_err:
                streak = self._write_syntax_streak.get(write_key, 0) + 1
                self._write_syntax_streak[write_key] = streak
                self._write_syntax_last_body[write_key] = content
                self.last_sandbox_passed = False
                self.last_sandbox_report = lint_err
                stop = ""
                if streak >= 3:
                    stop = (
                        "\n\n⛔ ЛИМИТ ПОПЫТОК ИСЧЕРПАН (3 подряд). НЕ повторяйте полный "
                        "write_file — начните с минимального валидного скрипта."
                    )
                return (
                    f"❌ ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ (синтаксис в {p.name}, "
                    f"попытка {streak}/3):\n{lint_err}\n"
                    f"Исправьте синтаксис и выполните `write_file \"{p}\"` ещё раз.{stop}"
                )
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                self._snapshot_before_edit(p)
                p.write_text(content, encoding="utf-8")
                self.edited_files.add(str(p.resolve()))
                self._sync_attachment_mirrors(p, content)
                self._clear_edit_syntax_guard(p)
            except OSError as exc:
                return f"Error writing file `{p}`: {exc}\nPlease choose a valid workspace or Desktop path."
            self.open_file = p
            self.current_line = 1
            try:
                self.memory.pin_file(p)
            except Exception:
                pass
            sb = self._run_auto_sandbox(p) if body_lines else None
            if sb is not None and not sb.passed:
                dep_note = self._missing_dependency_note(p, sb)
                if dep_note:
                    return (
                        f"⚠️ Файл `{p}` записан ({len(content.splitlines())} строк), "
                        f"НО НЕ ХВАТАЕТ ЗАВИСИМОСТИ:{inherit_note}\n"
                        f"{sb.summary_report}"
                        + dep_note
                        + "\n" + self._render_compact_snippet(p, center_line=sb.first_error_line or 1, radius=8)
                    )
                streak = self._write_syntax_streak.get(write_key, 0) + 1
                self._write_syntax_streak[write_key] = streak
                self._write_syntax_last_body[write_key] = content
                err_center = sb.first_error_line or 1
                stop = ""
                if streak >= 3:
                    stop = (
                        "\n\n⛔ ЛИМИТ ПОПЫТОК ИСЧЕРПАН (3 подряд). НЕ повторяйте полный "
                        "write_file — начните с минимального валидного скрипта."
                    )
                return (
                    f"⚠️ Файл `{p}` записан ({len(content.splitlines())} строк), "
                    f"НО ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ (попытка {streak}/3):{inherit_note}\n"
                    f"{sb.summary_report}\n\n"
                    + self._render_compact_snippet(p, center_line=err_center, radius=12)
                    + stop
                )
            self._write_syntax_streak.pop(write_key, None)
            self._write_syntax_last_body.pop(write_key, None)
            sb_note = f"\n{sb.summary_report}" if sb is not None else ""
            return (
                f"✅ Файл `{p}` успешно создан и записан ({len(content.splitlines())} строк), добавлен в файловый контекст ИИ!"
                f"{inherit_note}{sb_note}\n" + self._render_window(p, 1)
            )

        if cmd == "create":
            if not args:
                return "Usage: create <filename>"
            p = self._resolve_path(raw_arg_tail or args[0], for_write=True)
            if is_binary_or_image_file(p):
                return f"Error: Refusing to create binary/image file `{p}` as text."
            if self._is_system_or_stdlib_path(p):
                return f"Error: Refusing to create/overwrite system file `{p}`."
            body_lines = lines[1:]
            if body_lines and body_lines[-1].strip() in ("end_of_file", "end_of_edit", "EOF"):
                body_lines = body_lines[:-1]
            initial_content = ("\n".join(body_lines) + "\n") if body_lines else ""
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                self._snapshot_before_edit(p)
                p.write_text(initial_content, encoding="utf-8")
                self.edited_files.add(str(p.resolve()))
                self._sync_attachment_mirrors(p, initial_content)
            except OSError as exc:
                return f"Error creating file `{p}`: {exc}\nPlease choose a valid workspace path."
            self.open_file = p
            self.current_line = 1
            try:
                self.memory.pin_file(p)
            except Exception:
                pass
            sb = self._run_auto_sandbox(p) if body_lines else None
            if sb is not None and not sb.passed:
                return (
                    f"⚠️ Файл `{p}` создан ({len(body_lines)} строк), НО ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ:\n"
                    f"{sb.summary_report}\n\n"
                    + self._render_compact_snippet(p, center_line=sb.first_error_line or 1, radius=12)
                )
            sb_note = f"\n{sb.summary_report}" if sb is not None else ""
            return f"✅ Файл `{p}` создан ({len(body_lines)} строк).{sb_note}\n" + self._render_window(p, 1)

        # 2. Linter-Guarded File Editor ACI commands (SWE-agent 0.7 `edit` & 1.0 `str_replace_editor`)
        if cmd == "edit":
            return self._handle_windowed_edit(action, lines, args)

        if cmd == "insert":
            return self._handle_insert(lines, args)

        if cmd == "str_replace_editor":
            return self._handle_str_replace_editor(lines, args)

        if cmd == "filemap":
            if not args and not self.open_file:
                return "Usage: filemap <file_path>"
            p = self._resolve_path(args[0]) if args else self.open_file
            assert p is not None
            return self._handle_filemap(p)

        if cmd in ("sandbox_test", "test_file", "verify"):
            if not args and not self.open_file:
                return "Usage: sandbox_test <file_path>"
            p = self._resolve_path(raw_arg_tail or args[0]) if args else self.open_file
            assert p is not None
            if p.is_dir():
                return (
                    f"❌ sandbox_test принимает файл, а не каталог: `{p}`. "
                    "Укажите конкретный файл, например `sandbox_test \"path/to/file.py\"`."
                )
            res = self._run_auto_sandbox(p)
            return res.summary_report

        # 3. Search ACI commands
        if cmd == "find_file":
            if not args:
                return "Usage: find_file <file_name_pattern> [<dir>]"
            search_root = self._resolve_path(args[1]) if len(args) > 1 else self.cwd
            return self._handle_find_file(args[0], search_root)

        if cmd == "search_dir":
            if not args:
                return "Usage: search_dir <search_term> [<dir>]"
            search_root = self._resolve_path(args[1]) if len(args) > 1 else self.cwd
            return self._handle_search_dir(args[0], search_root)

        if cmd == "search_file":
            if not args:
                return "Usage: search_file <search_term> [<file>]"
            target_file = self._resolve_path(args[1]) if len(args) > 1 else self.open_file
            if not target_file or not target_file.exists():
                return "Error: Please specify a valid file or open one first."
            return self._handle_search_file(args[0], target_file)

        # GitHub / IDE workflow
        if cmd in ("repo_clone", "repo_status", "repo_files", "repo_pull", "repo_install", "repo_test", "repo_context", "repo_open", "editor_open"):
            from vortexcode.desktop.editor import launch_editor
            from vortexcode.repos import service as repo_service

            if not args:
                return f"Usage: {cmd} <path_or_url>"
            target = args[0]
            try:
                if cmd == "repo_clone":
                    name = args[1] if len(args) > 1 else None
                    info = repo_service.clone_repo(target, name=name)
                    ctx = repo_service.scan_context(info.path)
                    self.cwd = Path(info.path)
                    for rel in ctx["files"][:40]:
                        try:
                            self.memory.pin_file(Path(info.path) / str(rel))
                        except Exception:
                            pass
                    return (
                        f"✅ Репозиторий склонирован: {info.path}\n"
                        f"Ветка: {info.branch or '—'} · файлов: {len(info.files)}\n"
                        f"Контекст: {len(ctx['files'])} файлов. Рабочая папка переключена."
                    )
                path = Path(target).expanduser()
                if cmd == "repo_status":
                    info = repo_service.repo_status(path)
                    return f"{info.name} · branch {info.branch or '—'} · files {len(info.files)}\n{info.path}"
                if cmd == "repo_files":
                    return "\n".join(repo_service.repo_status(path).files[:200])
                if cmd == "repo_pull":
                    return repo_service.pull_repo(path)
                if cmd == "repo_install":
                    return repo_service.install_dependencies(path)
                if cmd == "repo_test":
                    return repo_service.run_tests(path)
                if cmd == "repo_context":
                    ctx = repo_service.scan_context(path)
                    for rel in ctx["files"][:40]:
                        try:
                            self.memory.pin_file(path / str(rel))
                        except Exception:
                            pass
                    return f"✅ В контекст добавлено {len(ctx['files'])} файлов."
                if cmd == "repo_open":
                    return "Открыто." if repo_service.open_folder(path) else "Не удалось открыть папку."
                if cmd == "editor_open":
                    proc = launch_editor(path)
                    return "Единственное окно Tkinter-редактора запущено." if proc else "Окно редактора для этой папки уже открыто."
            except Exception as exc:
                return f"Ошибка {cmd}: {exc}"
            return f"Неизвестная repo-команда: {cmd}"

        # 4. Multimodal & Attachment ACI commands
        if cmd == "view_image":
            if not args:
                return "Usage: view_image <image_path>"
            p = self._resolve_path(args[0])
            if not p.exists():
                return f"Error: Image file '{args[0]}' does not exist."
            rec = self.attachments.attach_path(p, copy_to_workspace=False)
            if rec.kind != "image" or not rec.base64_data:
                return f"Error: '{args[0]}' is not a supported image or exceeds size limit."
            return f"![{rec.name}](data:{rec.mime_type};base64,{rec.base64_data})"

        if cmd == "attach_file":
            if not args:
                return "Usage: attach_file <path_or_url>"
            target = args[0]
            try:
                if target.startswith(("http://", "https://")):
                    rec = self.attachments.attach_url(target)
                else:
                    rec = self.attachments.attach_path(self._resolve_path(target))
                return rec.to_markdown_block(include_base64_images=False)
            except Exception as exc:
                return f"Attachment error: {exc}"

        if cmd == "list_attachments":
            return self.attachments.render_for_prompt(include_base64_images=False)

        # 5. EnIGMA Offensive & Defensive Cybersecurity ACI commands
        if cmd == "binary_inspect":
            if not args:
                return "Usage: binary_inspect <file_path>"
            return self._handle_binary_inspect(self._resolve_path(args[0]))

        if cmd == "hex_view":
            if not args:
                return "Usage: hex_view <file_path> [offset] [length]"
            offset = int(args[1], 0) if len(args) > 1 else 0
            length = int(args[2], 0) if len(args) > 2 else 256
            return self._handle_hex_view(self._resolve_path(args[0]), offset, length)

        if cmd == "crypto_codec":
            if len(args) < 2:
                return "Usage: crypto_codec <base64_enc|base64_dec|hex_enc|hex_dec|rot13|url_dec|sha256|md5|xor> <data> [key]"
            return self._handle_crypto_codec(args[0], args[1], args[2] if len(args) > 2 else "")

        if cmd == "flag_scan":
            target_str = args[0] if args else str(self.cwd)
            custom_pat = args[1] if len(args) > 1 else None
            return self._handle_flag_scan(target_str, custom_pat)

        if cmd == "vuln_scan":
            target_path = self._resolve_path(args[0]) if args else self.cwd
            return self._handle_vuln_scan(target_path)

        if cmd == "http_probe":
            if len(args) < 2:
                return "Usage: http_probe <GET|POST|HEAD|OPTIONS> <url> [body_or_json]"
            body = " ".join(args[2:]) if len(args) > 2 else None
            return self._handle_http_probe(args[0], args[1], body)

        if cmd == "port_scan":
            if not args:
                return "Usage: port_scan <host> [ports_csv_or_range]"
            ports_spec = args[1] if len(args) > 1 else "21,22,80,443,3000,5000,8000,8080,8443,8765"
            return self._handle_port_scan(args[0], ports_spec)

        # 6. EnIGMA Interactive Session commands
        if cmd == "session_open":
            if len(args) < 2:
                return "Usage: session_open <session_id> <command_or_tcp://host:port>"
            sid = args[0]
            target_cmd = " ".join(args[1:])
            if sid in self.sessions:
                self.sessions[sid].close()
            try:
                sess = _InteractiveSession(sid, target_cmd, self.cwd)
                self.sessions[sid] = sess
                time.sleep(0.3)
                initial = sess.read()
                return f"[Session '{sid}' opened -> {target_cmd}]\n{initial}"
            except Exception as exc:
                return f"Failed to open session '{sid}': {exc}"

        if cmd == "session_send":
            if len(args) < 2:
                return "Usage: session_send <session_id> <payload>"
            sid = args[0]
            payload = " ".join(args[1:])
            if sid not in self.sessions:
                return f"Error: Session '{sid}' not found."
            return self.sessions[sid].send(payload)

        if cmd == "session_read":
            if not args:
                return "Usage: session_read <session_id>"
            sid = args[0]
            if sid not in self.sessions:
                return f"Error: Session '{sid}' not found."
            return self.sessions[sid].read()

        if cmd == "session_close":
            if not args:
                return "Usage: session_close <session_id>"
            sid = args[0]
            if sid in self.sessions:
                self.sessions.pop(sid).close()
                return f"[Session '{sid}' closed]"
            return f"Session '{sid}' not found."

        # 7. Submit & Forfeit commands
        if cmd == "submit":
            submission_note = action[len(tokens[0]) :].strip()
            diff = self.get_diff()
            return f"{SUBMIT_MARKER}\n{submission_note or diff}"

        if cmd in ("exit_forfeit", "forfeit"):
            return FORFEIT_MARKER

        # 8. Built-in `cd` handling to persist working directory across steps
        if cmd == "cd":
            # If the line chains/redirects commands (e.g. `cd dir && ls -la`),
            # hand it to the real shell instead of treating the whole tail as a path.
            chain_ops = {"&&", "||", ";", "|", "&"}
            has_chain = any(t in chain_ops for t in args) or any(
                re.fullmatch(r"\d*[<>]{1,2}&?\d*", t) for t in args
            )
            if has_chain:
                return self._execute_shell(action, timeout=timeout)
            default_cd = self.desktop_dir if self.workspace_dir == self.harness_root else self.workspace_dir
            target_dir = self._resolve_path(raw_arg_tail or (args[0] if args else "")) if args else default_cd
            if target_dir.exists() and target_dir.is_dir():
                self.cwd = target_dir
                return f"Changed working directory to {self.cwd}"
            return f"Error: Directory '{target_dir}' does not exist."

        # 9. General Shell / Bash / PowerShell Command Execution
        return self._execute_shell(action, timeout=timeout)

    # =========================================================================
    # ACI Helper Implementations
    # =========================================================================
    def _handle_windowed_edit(self, raw_action: str, lines: list[str], args: list[str]) -> str:
        """
        Implements SWE-agent's `edit <start_line>:<end_line>\n<replacement_text>\nend_of_edit`
        with automatic syntax linting and rollback on syntax error!
        Also supports `edit <filepath> <start_line>:<end_line>` if the model passes a file path directly.
        """
        range_arg = args[0] if args else "1:1"
        if len(args) >= 2 and ":" in args[-1] and args[-1].split(":", 1)[0].isdigit():
            # Model passed `edit <filepath> <start>:<end>`
            range_arg = args[-1]
            first_l = lines[0].strip()
            path_part = first_l[len("edit") : first_l.rfind(range_arg)].strip().strip("\"'<>")
            if path_part:
                p_cand = self._resolve_path(path_part, for_write=True)
                if is_binary_or_image_file(p_cand):
                    return f"Error: Refusing to edit binary/image file `{p_cand.name}` as text."
                if self._is_system_or_stdlib_path(p_cand):
                    return (
                        f"Error: Refusing to edit Python standard library / system file `{p_cand}`. "
                        "Open the user's script file first."
                    )
                redirected = self._redirect_away_from_stdlib_or_staging(p_cand)
                if redirected is not None:
                    p_cand = self._redirect_harness_write_to_desktop(redirected)
                p_cand.parent.mkdir(parents=True, exist_ok=True)
                if not p_cand.exists():
                    p_cand.write_text("", encoding="utf-8")
                self.open_file = p_cand

        if self.open_file is not None and is_binary_or_image_file(self.open_file):
            return f"Error: Refusing to edit binary/image file `{self.open_file.name}` as text."
        if self.open_file is not None and self._is_system_or_stdlib_path(self.open_file):
            return (
                f"Error: Refusing to edit Python standard library / system file `{self.open_file}`. "
                "Open the user's script file first."
            )
        if self.open_file is not None:
            redirected_open = self._redirect_away_from_stdlib_or_staging(self.open_file)
            if redirected_open is not None:
                self.open_file = redirected_open
            self.open_file = self._redirect_harness_write_to_desktop(self.open_file)

        if not self.open_file:
            return "Error: No file is currently open. Use `write_file <filename>` or `open <file>` first."
        if not self.open_file.exists():
            self.open_file.parent.mkdir(parents=True, exist_ok=True)
            self.open_file.write_text("", encoding="utf-8")
        if self._is_edit_force_rewrite_blocked(self.open_file):
            return self._force_rewrite_message(self.open_file)
        if ":" not in range_arg:
            range_arg = "1:1"
        try:
            start_s, end_s = range_arg.split(":", 1)
            start_line = int(start_s)
            end_line = int(end_s)
        except ValueError:
            return "Error: Line range must be integers formatted as `<start_line>:<end_line>`."

        body_lines = lines[1:]
        if body_lines and body_lines[-1].strip() in ("end_of_edit", "EOF"):
            body_lines = body_lines[:-1]
        replacement = "\n".join(body_lines)

        orig_text = self.open_file.read_text(encoding="utf-8", errors="replace")
        orig_lines = orig_text.splitlines()
        start_idx = max(0, start_line - 1)
        end_idx = min(len(orig_lines), end_line)

        new_lines = orig_lines[:start_idx] + (replacement.splitlines() if replacement else []) + orig_lines[end_idx:]
        new_text = "\n".join(new_lines) + ("\n" if orig_text.endswith("\n") or new_lines else "")

        if new_text == orig_text:
            if str(self.open_file.resolve()) in self.edited_files:
                return (
                    f"No changes applied: lines {start_line}:{end_line} in `{self.open_file}` already match your replacement exactly.\n"
                    "Do NOT repeat this edit; call `submit <что сделано>` to complete the task."
                )
            return (
                f"No changes applied: lines {start_line}:{end_line} in `{self.open_file}` already match your replacement "
                f"(0 changes have been made to `{self.open_file}` so far!).\n"
                f"Do NOT call `submit` yet — inspect the actual lines that need changes or rewrite the file with `write_file \"{self.open_file}\"`."
            )

        lint_err = self._lint_content(self.open_file, new_text)
        if lint_err and self.open_file.suffix.lower() == ".py":
            recovered = self._try_auto_fix_python_edit(
                self.open_file, orig_text, orig_lines, start_idx, end_idx, replacement
            )
            if recovered is not None:
                new_lines, new_text = recovered
                lint_err = None

        if lint_err:
            assert self.open_file is not None
            streak, blocked = self._register_edit_syntax_error(self.open_file)
            ctx_s = max(1, start_line - 5)
            ctx_e = min(len(orig_lines), end_line + 5)
            local_ctx = "\n".join(f"{i}:{orig_lines[i - 1]}" for i in range(ctx_s, ctx_e + 1)) if orig_lines else "(empty file)"
            guard_note = ""
            if blocked:
                guard_note = (
                    f"\n\n⛔ ЧАСТИЧНЫЕ EDIT ЗАБЛОКИРОВАНЫ (SyntaxError подряд: {streak}). "
                    "Перезапишите файл целиком:\n"
                    f'write_file "{self.open_file}"\n<полный корректный код>\nend_of_file\n'
                )
            return (
                f"Your edit to `{self.open_file}` (lines {start_line}:{end_line}) was NOT applied because it introduced a syntax error:\n"
                f"{lint_err}\n"
                f"Current lines {ctx_s}:{ctx_e} in `{self.open_file}`:\n"
                f"{local_ctx}\n"
                f"Please fix the line numbers/indentation, OR replace the entire file cleanly using:\n"
                f"write_file \"{self.open_file}\"\n<full valid code>\nend_of_file\n"
                f"{guard_note}\n"
                + self._render_window(self.open_file, center_line=max(1, start_line - 5))
            )

        try:
            self._snapshot_before_edit(self.open_file)
            self.open_file.write_text(new_text, encoding="utf-8")
            self.edited_files.add(str(self.open_file.resolve()))
            self._sync_attachment_mirrors(self.open_file, new_text)
            self._clear_edit_syntax_guard(self.open_file)
        except OSError as exc:
            return f"Error writing file `{self.open_file}`: {exc}\nPlease choose a valid file path to edit."
        sb = self._run_auto_sandbox(self.open_file)
        if not sb.passed:
            dep_note = self._missing_dependency_note(self.open_file, sb)
            if dep_note:
                return (
                    f"⚠️ Файл обновлен (`{self.open_file}`, строки {start_line}:{end_line}), "
                    f"НО НЕ ХВАТАЕТ ЗАВИСИМОСТИ:\n{sb.summary_report}"
                    + dep_note
                )
            err_center = sb.first_error_line or start_line
            return (
                f"⚠️ Файл обновлен (`{self.open_file}`, строки {start_line}:{end_line}), НО ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ:\n"
                f"{sb.summary_report}\n\n"
                + self._render_window(self.open_file, center_line=max(1, err_center - 8))
            )
        return (
            f"✅ Файл обновлен и проверен в песочнице (`{self.open_file}`, строки {start_line}:{end_line}, всего {len(new_lines)} строк).\n"
            f"{sb.summary_report}\n"
            "Если все нужные правки готовы — вызови `submit <краткое описание сделанных изменений>`.\n"
            + self._render_window(self.open_file, center_line=max(1, start_line - 5))
        )

    def _handle_3d_command(
        self,
        cmd: str,
        args: list[str],
        raw_arg_tail: str,
        lines: list[str] | None = None,
    ) -> str:
        from vortexcode.three_d.builder import scene_from_text
        from vortexcode.three_d.manager import ThreeDError

        try:
            manager = self.get_3d_manager()
            if cmd in ("make_3d_game", "create_3d_game"):
                if not args:
                    raw_name = raw_arg_tail.strip().strip("\"'<>")
                    if not raw_name:
                        return (
                            'Usage: make_3d_game "<название>" [описание] [JSON сцены в конце]'
                        )
                    args = [raw_name]
                name = args[0]
                rest = list(args[1:])
                scene = None
                html_code: str | None = None
                scene_source = "fallback"
                description_parts: list[str] = []
                if "--html-file" in rest:
                    idx = rest.index("--html-file")
                    if idx + 1 < len(rest):
                        html_path = Path(rest[idx + 1]).expanduser()
                        if not html_path.is_absolute():
                            html_path = (self.cwd / html_path).resolve()
                        html_code = html_path.read_text(encoding="utf-8")
                        scene_source = "html-file"
                        description_parts = rest[:idx] + rest[idx + 2 :]
                    else:
                        return "Usage: make_3d_game \"<название>\" --html-file <file.html>"
                elif "--scene-file" in rest:
                    idx = rest.index("--scene-file")
                    if idx + 1 < len(rest):
                        scene_path = Path(rest[idx + 1]).expanduser()
                        if not scene_path.is_absolute():
                            scene_path = (self.cwd / scene_path).resolve()
                        scene = scene_from_text(scene_path.read_text(encoding="utf-8"))
                        scene_source = "scene-file"
                        description_parts = rest[:idx] + rest[idx + 2 :]
                    else:
                        return "Usage: make_3d_game \"<название>\" --scene-file <file.json>"
                else:
                    description_parts = rest
                    body_lines = list(lines or [])[1:]
                    body = "\n".join(body_lines).strip()
                    if body and "{" in body:
                        scene = scene_from_text(body)
                        scene_source = "scene-json"
                description = " ".join(description_parts).strip()
                prompt = " ".join([name, description]).strip()
                record = manager.create_game(
                    name,
                    description=description,
                    prompt=prompt,
                    scene=scene,
                    html=html_code,
                )
                kind_line = (
                    f"сцена: {scene_source} · формат: {record.format} · объектов: {len(record.scene.objects)}"
                    if record.format == "html"
                    else f"сцена: {scene_source} · цель={record.scene.goal} · объектов: {len(record.scene.objects)}"
                )
                return (
                    f"✅ 3D-игра создана: {record.name}\n"
                    f"slug: {record.slug}\n"
                    f"{kind_line}\n"
                    f"папка: {manager.root / record.slug}\n"
                    f"запуск: run_3d_game {record.slug}"
                )
            if cmd == "list_3d_games":
                games = manager.list_games()
                if not games:
                    return (
                        "3D-игр пока нет. Создай: "
                        'make_3d_game "Моя игра" "описание игры"'
                    )
                rows = ["🎮 3D-игры:"]
                for game in games:
                    rows.append(
                        f"- {game['slug']} · {game['name']} · цель={game['goal']} · "
                        f"объектов={game['objects']} · {game['updated_at']}"
                    )
                return "\n".join(rows)
            if cmd == "run_3d_game":
                slug = args[0] if args else raw_arg_tail.strip().strip("\"'<>")
                if not slug:
                    return "Usage: run_3d_game <slug>"
                port_raw = os.environ.get("VORTEX_CLIENT_PORT", "").strip()
                port = int(port_raw) if port_raw.isdigit() else None
                result = manager.run_game(slug, port=port, open_browser=True)
                return (
                    f"🎮 Запуск 3D-игры `{result['slug']}`\n"
                    f"URL: {result['url']}\n"
                    f"файл: {result['path']}\n"
                    f"браузер: {'открыт' if result['opened'] else 'не открылся автоматически'}"
                )
            if cmd == "open_3d_editor":
                port = 8765
                if args and str(args[0]).isdigit():
                    port = int(args[0])
                elif os.environ.get("VORTEX_CLIENT_PORT", "").isdigit():
                    port = int(os.environ["VORTEX_CLIENT_PORT"])
                url = f"http://127.0.0.1:{port}/3d"
                try:
                    from vortexcode.desktop import open_in_browser

                    opened = open_in_browser(url)
                except Exception:
                    opened = False
                return (
                    f"🧊 3D Studio: {url}\n"
                    f"браузер: {'открыт' if opened else 'открой URL вручную (нужен запущенный server/Client Port)'}"
                )
            if cmd == "delete_3d_game":
                slug = args[0] if args else raw_arg_tail.strip().strip("\"'<>")
                if not slug:
                    return "Usage: delete_3d_game <slug>"
                removed = manager.delete_game(slug)
                return (
                    f"🗑 3D-игра удалена: {slug}"
                    if removed
                    else f"3D-игра не найдена: {slug}"
                )
        except (ThreeDError, ValueError) as exc:
            return f"❌ 3D: {exc}"
        except Exception as exc:
            return f"❌ Ошибка 3D ({cmd}): {exc}"
        return ""

    def _handle_release_command(self, cmd: str, args: list[str]) -> str:
        from vortexcode.release.docker_gate import run_docker_gate

        workspace = self.workspace_dir
        engine: str | None = None
        keep_image = False
        timeout = 900.0
        index = 0
        while index < len(args):
            arg = str(args[index])
            if arg == "--keep-image":
                keep_image = True
                index += 1
            elif arg in ("--workspace", "-w") and index + 1 < len(args):
                workspace = args[index + 1]
                index += 2
            elif arg == "--engine" and index + 1 < len(args):
                engine = args[index + 1]
                index += 2
            elif arg == "--timeout" and index + 1 < len(args):
                try:
                    timeout = float(args[index + 1])
                except ValueError:
                    timeout = 900.0
                index += 2
            else:
                index += 1
        try:
            result = run_docker_gate(
                workspace=workspace,
                engine=engine,
                keep_image=keep_image,
                timeout=timeout,
            )
        except Exception as exc:
            return f"❌ Docker-гейт: {exc}"
        return result.format_report()

    def _handle_computer_command(
        self,
        cmd: str,
        args: list[str],
        raw_arg_tail: str,
        lines: list[str],
    ) -> str:
        import json as _json

        from vortexcode.desktop.computer import (
            ComputerError,
            PermissionDenied,
            ScreenshotError,
        )

        computer = self.get_computer_use()
        arg_text = raw_arg_tail.strip()
        try:
            if cmd in ("computer_status", "computer_help", "computer_capabilities"):
                caps = computer.capabilities()
                rows = [
                    "🖥 УПРАВЛЕНИЕ КОМПЬЮТЕРОМ (Computer Use)",
                    f"Сессия: {caps.get('session')} · DISPLAY={caps.get('display')} · Wayland={caps.get('wayland')}",
                    f"Ввод: {caps.get('input_backend')} · своя мышка: {caps.get('virtual_mouse')} · окно разрешений: {caps.get('permission_window')}",
                    f"Скриншоты: {', '.join(caps.get('screenshot_backends') or [])}",
                    f"Обои GNOME/gsettings: {caps.get('gsettings') or 'недоступно'}",
                    f"TTL бэкапов: {caps.get('backup_ttl_hours')} ч · каталог: {caps.get('backup_dir')}",
                    f"Скриншоты сохраняются в: {caps.get('screenshots_dir')}",
                    f"Активных бэкапов: {len(caps.get('backups') or [])}",
                    "Команды: screenshot [path], screen_size, mouse_position, mouse_move x y, "
                    "mouse_click/click x y [left|right|middle], mouse_double_click x y, "
                    "mouse_right_click x y, mouse_drag x1 y1 x2 y2 [button], mouse_scroll up|down [n], "
                    "type_text <text>, key_press <key>, hotkey <combo>, set_wallpaper <image>, "
                    "wallpaper_status, wallpaper_restore <backup_id>, computer_backups, computer_cleanup",
                ]
                return "\n".join(rows)

            if cmd == "screen_size":
                width, height = computer.screen_size()
                return f"Размер экрана: {width}x{height}"

            if cmd == "mouse_position":
                x, y = computer.get_mouse_position()
                return f"Виртуальная мышь: ({x}, {y})"

            if cmd == "mouse_move":
                if len(args) < 2:
                    return "Usage: mouse_move <x> <y>"
                return computer.mouse_move(args[0], args[1])

            if cmd in ("mouse_click", "click"):
                if not args:
                    return computer.mouse_click()
                if len(args) < 2:
                    return "Usage: mouse_click <x> <y> [left|right|middle] | click [x y]"
                button = args[2].lower() if len(args) > 2 else "left"
                return computer.mouse_click(args[0], args[1], button=button)

            if cmd == "mouse_double_click":
                if len(args) < 2:
                    return "Usage: mouse_double_click <x> <y>"
                return computer.mouse_double_click(args[0], args[1])

            if cmd == "mouse_right_click":
                if len(args) < 2:
                    return "Usage: mouse_right_click <x> <y>"
                return computer.mouse_right_click(args[0], args[1])

            if cmd == "mouse_drag":
                if len(args) < 4:
                    return "Usage: mouse_drag <x1> <y1> <x2> <y2> [left|right|middle]"
                button = args[4].lower() if len(args) > 4 else "left"
                return computer.mouse_drag(args[0], args[1], args[2], args[3], button=button)

            if cmd == "mouse_scroll":
                direction = args[0] if args else "down"
                amount = 3
                if len(args) > 1:
                    try:
                        amount = int(args[1])
                    except ValueError:
                        return "Usage: mouse_scroll <up|down> [amount]"
                return computer.mouse_scroll(direction, amount)

            if cmd in ("type_text", "write_text"):
                text = arg_text
                if text == "" and args:
                    text = " ".join(args)
                if not text:
                    return "Usage: type_text <text>"
                return computer.type_text(text)

            if cmd in ("key_press", "press_key"):
                key = arg_text or (args[0] if args else "")
                if not key:
                    return "Usage: key_press <key> [combo]"
                return computer.press_key(key)

            if cmd in ("hotkey", "key_combo"):
                combo = re.sub(r"\s*\+\s*", "+", arg_text or (args[0] if args else ""))
                if not combo:
                    return "Usage: hotkey <ctrl+c|ctrl+alt+t|...>"
                return computer.hotkey(combo)

            if cmd in ("set_wallpaper", "wallpaper_set"):
                raw_image = arg_text or (args[0] if args else "")
                if not raw_image:
                    return "Usage: set_wallpaper <image path>"
                result = computer.set_wallpaper(raw_image)
                return (
                    f"✅ Обои установлены: {result['image']}\n"
                    f"Изменены ключи: {', '.join(result['changed'])}\n"
                    f"Бэкап: `{result['backup_id']}` · удалится автоматически "
                    f"через {result['ttl_hours']:.0f} ч (до {result['expires_at']})"
                )

            if cmd == "wallpaper_status":
                return _json.dumps(computer.wallpaper_status(), ensure_ascii=False, indent=2)

            if cmd in ("wallpaper_restore", "restore_wallpaper"):
                backup_id = arg_text or (args[0] if args else "")
                if not backup_id:
                    return "Usage: wallpaper_restore <backup_id>"
                result = computer.restore_wallpaper(backup_id)
                return (
                    f"✅ Обои восстановлены из бэкапа `{result['backup_id']}`.\n"
                    f"Восстановлены ключи: {', '.join(result['restored'])}"
                )

            if cmd in ("computer_backups", "backups_list"):
                backups = computer.list_backups()
                return _json.dumps(backups, ensure_ascii=False, indent=2)

            if cmd in ("computer_cleanup", "cleanup_backups"):
                removed = computer.cleanup_backups()
                return (
                    f"Удалено просроченных/использованных бэкапов: {len(removed)}"
                    + (f" ({', '.join(removed)})" if removed else "")
                )

            if cmd in ("screenshot", "screen_shot"):
                target = arg_text or None
                shot = computer.screenshot(target)
                attach_note = ""
                try:
                    record = self.attachments.attach_path(str(shot["path"]))
                    attach_note = (
                        f"\nВложение: id={getattr(record, 'id', '?')}, "
                        f"name={getattr(record, 'name', '?')} (изображение добавлено в контекст)."
                    )
                except Exception as exc:
                    attach_note = f"\n(Не удалось прикрепить скриншот: {exc})"
                return (
                    f"✅ Скриншот сохранён: {shot['path']}\n"
                    f"Размер: {shot['width']}x{shot['height']} · {shot['bytes']} байт · "
                    f"backend={shot['backend']}{attach_note}"
                )

            return f"❌ Неизвестная команда управления компьютером: {cmd}"
        except PermissionDenied as exc:
            return f"⛔ Разрешение не получено: {exc}"
        except (ScreenshotError, ComputerError) as exc:
            return f"❌ Компьютер: {exc}"
        except Exception as exc:
            return f"❌ Ошибка управления компьютером ({cmd}): {exc}"

    def _handle_read_document(self, args: list[str]) -> str:
        from vortexcode.attachments.extractors import (
            DOCUMENT_EXTENSIONS,
            extract_document_text,
        )

        if not args:
            return "Usage: read_document <file_path>"
        path = self._resolve_path(args[0])
        if not path.is_file():
            return f"Error: file not found: `{path}`"
        if path.suffix.lower() not in DOCUMENT_EXTENSIONS:
            supported = ", ".join(sorted(DOCUMENT_EXTENSIONS))
            return (
                f"Error: unsupported document type `{path.suffix}`. "
                f"Supported: {supported}"
            )
        result = extract_document_text(path, max_chars=30000)
        if not result.ok or not result.text.strip():
            reason = result.metadata.get("error") or result.metadata.get("note") or "empty"
            return f"❌ Не удалось извлечь текст из `{path}`: {reason}"
        return (
            f"📄 Document: {path} | extractor={result.extractor} | "
            f"chars={len(result.text)}\n\n{result.text}"
        )

    def _handle_lean_check(self, args: list[str]) -> str:
        from vortexcode.equations.solver import run_lean_check

        if not args:
            return "Usage: lean_check <file.lean>"
        path = self._resolve_path(args[0])
        if not path.is_file():
            return f"Error: Lean file not found: `{path}`"
        if path.suffix.lower() != ".lean":
            return f"Error: expected a .lean file, got `{path.suffix}`"
        snippet = path.read_text(encoding="utf-8", errors="replace")
        check = run_lean_check(snippet)
        return f"Lean file: {path}\n{check.format()}"

    def _is_word_document_task(self) -> bool:
        """True when the current task asks for a document/data deliverable.

        Broadened beyond Word: any document/office/PDF/essay deliverable must be
        produced with make_* tools, not by writing prose into a Python script.
        """
        mode = (self.runtime_mode or "").lower()
        text = (self.current_task_text or "").lower()
        fmt = (
            "word", ".doc", ".docs", ".docx", "ворд", "форд", "докс", "ексел", "эксел",
            "excel", ".xls", ".xlsx", "эксель", "powerpoint", ".ppt", ".pptx",
            "поверпоинт", "ппт", "пптикс", "презентац", ".pdf", "pdf", ".csv",
            ".rtf", ".odt", ".ods", ".odp",
        )
        subject = (
            "рассказ", "эссе", "документ", "отчёт", "отчет", "реферат",
            "презентац", "таблиц", "слайд", "статья", "статью", "письмо",
            "резюме", "сочинение", "report", "essay", "document", "presentation",
            "spreadsheet",
        )
        verb = (
            "созда", "сдела", "сгенерир", "напиши", "подготов", "состав",
            "оформи", "сформиру", "сохрани", "create", "make", "generate", "write",
            "build", "export",
        )
        is_docs = mode in ("docs", "doc", "document", "documents")
        has_fmt = any(t in text for t in fmt)
        has_subject = any(t in text for t in subject)
        has_verb = any(t in text for t in verb)
        if is_docs:
            return True
        return has_fmt or (has_subject and has_verb)

    def _handle_make_docx(
        self, lines: list[str], args: list[str], raw_arg_tail: str
    ) -> str:
        """Create a .docx directly from Markdown without generating a Python script."""

        from vortexcode.docs.deps import ensure_dependency

        ok_dep, dep_msg = ensure_dependency("python-docx", "docx")
        if not ok_dep:
            return f"❌ {dep_msg}\nАльтернатива: создайте `.md` через `write_file`."
        from docx import Document
        raw_target = (args[0] if args else raw_arg_tail).strip().strip("\"'<>")
        if not raw_target:
            return "Usage: make_docx <file_path>\n<markdown>\nend_of_docx"
        target = self._resolve_path(raw_target, for_write=True)
        if target.suffix.lower() != ".docx":
            target = target.with_suffix(".docx")
        if self._is_system_or_stdlib_path(target):
            return f"Error: Refusing to write document to system path `{target}`."

        body = lines[1:]
        while body and body[-1].strip() in ("end_of_docx", "```", "EOF", "end_of_file"):
            body.pop()
        if not any(line.strip() for line in body):
            return "Error: пустой документ. Передайте Markdown между заголовком и end_of_docx."

        generic_markers = (
            "данный раздел предназначен для размещения",
            "общая информация о документе",
            "тип документа: подробный отчёт",
            "формат: microsoft word",
            "сохраняется в папке «загрузки»",
            "дата подготовки: текущая сессия",
            "при необходимости отчёт можно дополнить",
            "введение и назначение документа",
        )
        joined = "\n".join(body).lower()
        hits = sum(1 for marker in generic_markers if marker in joined)
        if hits >= 2:
            return (
                "⚠️ Шаблонный отчёт отклонён: текст состоит из универсальных заглушек. "
                "Нужны конкретные факты из проекта/запроса: имена файлов, модулей, команд, "
                "портов, конфигураций и реальные выводы. Перепиши отчёт по существу и повтори "
                '`make_docx "<путь>"`. Файл НЕ создан.'
            )

        document = Document()
        index = 0
        while index < len(body):
            stripped = body[index].strip()
            if not stripped:
                index += 1
                continue
            if stripped.startswith("|") and stripped.endswith("|"):
                rows: list[list[str]] = []
                while index < len(body) and body[index].strip().startswith("|"):
                    row = body[index].strip().strip("|")
                    cells = [cell.strip() for cell in row.split("|")]
                    if not all(set(cell) <= set("-: ") for cell in cells):
                        rows.append(cells)
                    index += 1
                if rows:
                    width = max(len(row) for row in rows)
                    table = document.add_table(rows=len(rows), cols=width)
                    try:
                        table.style = "Light List Accent 1"
                    except Exception:
                        pass
                    for row_index, row in enumerate(rows):
                        for col_index in range(width):
                            value = row[col_index] if col_index < len(row) else ""
                            table.rows[row_index].cells[col_index].text = value
                continue
            if stripped.startswith("#"):
                level = min(3, len(stripped) - len(stripped.lstrip("#")))
                text = stripped[level:].strip()
                if text:
                    document.add_heading(text, level=level)
                index += 1
                continue
            if stripped.startswith(("- ", "* ")):
                document.add_paragraph(stripped[2:].strip(), style="List Bullet")
                index += 1
                continue
            if re.match(r"^\d+[.)]\s+", stripped):
                text = re.sub(r"^\d+[.)]\s+", "", stripped)
                document.add_paragraph(text, style="List Number")
                index += 1
                continue
            document.add_paragraph(stripped.replace("**", "").replace("__", ""))
            index += 1

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                from vortexcode.security import backup_before_overwrite

                backup_before_overwrite(target)
            document.save(str(target))
        except Exception as exc:
            return f"Error saving DOCX `{target}`: {exc}"
        if not target.is_file():
            return f"❌ DOCX не создан: {target}"
        size = target.stat().st_size
        if size <= 0:
            return f"❌ DOCX пуст: {target}"
        self.edited_files.add(str(target.resolve()))
        try:
            check = Document(str(target))
            paragraphs = len([p for p in check.paragraphs if p.text.strip()])
            tables = len(check.tables)
        except Exception:
            paragraphs = tables = 0
        return (
            f"✅ DOCX создан: {target} | {size} байт | абзацев: {paragraphs} | таблиц: {tables}\n"
            "Проверка: файл существует и читается. Отдельный Python-скрипт для документа не нужен."
        )

    def _handle_make_xlsx(
        self, lines: list[str], args: list[str], raw_arg_tail: str
    ) -> str:
        """Create a real .xlsx workbook from Markdown pipe tables."""

        from vortexcode.docs.deps import ensure_dependency

        ok_dep, dep_msg = ensure_dependency("openpyxl", "openpyxl")
        if not ok_dep:
            return f"❌ {dep_msg}\nАльтернатива: создайте `.csv` через `make_csv`/`write_file`."
        import openpyxl
        from openpyxl.styles import Font
        raw_target = (args[0] if args else raw_arg_tail).strip().strip("\"'<>")
        if not raw_target:
            return "Usage: make_xlsx <file_path>\n<markdown>\nend_of_xlsx"
        target = self._resolve_path(raw_target, for_write=True)
        if target.suffix.lower() != ".xlsx":
            target = target.with_suffix(".xlsx")
        if self._is_system_or_stdlib_path(target):
            return f"Error: Refusing to write document to system path `{target}`."

        body = lines[1:]
        while body and body[-1].strip() in ("end_of_xlsx", "```", "EOF", "end_of_file"):
            body.pop()
        if not any(line.strip() for line in body):
            return "Error: пустой документ. Передайте Markdown с таблицами."

        sheets: dict[str, list[list[str]]] = {"Sheet1": []}
        charts: dict[str, list[str]] = {}
        current = "Sheet1"
        for line in body:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("## "):
                title = re.sub(r"[\[\]:*?/\\]", "_", stripped[3:].strip())[:31]
                current = title or "Sheet1"
                sheets.setdefault(current, [])
                continue
            if stripped.startswith("chart:") or stripped.startswith("> chart:"):
                spec = stripped.split(":", 1)[1].strip()
                charts.setdefault(current, []).append(spec)
                continue
            if stripped.startswith("|") and stripped.endswith("|"):
                cells = [cell.strip() for cell in stripped.strip("|").split("|")]
                if all(set(cell) <= set("-: ") for cell in cells):
                    continue
                sheets[current].append(cells)
            else:
                sheets[current].append([stripped])

        non_empty = {name: rows for name, rows in sheets.items() if rows}
        if non_empty:
            sheets = non_empty
        workbook = openpyxl.Workbook()
        workbook.remove(workbook.active)
        total_rows = 0
        for name, rows in sheets.items():
            worksheet = workbook.create_sheet(title=(name or "Sheet1")[:31])
            for row in rows:
                worksheet.append([_coerce_cell(value) for value in row])
                total_rows += 1
            if worksheet.max_row >= 1:
                for cell in worksheet[1]:
                    cell.font = Font(bold=True)
                worksheet.freeze_panes = "A2"
                for column in worksheet.columns:
                    length = max(
                        (len(str(cell.value)) if cell.value is not None else 0)
                        for cell in column
                    )
                    worksheet.column_dimensions[column[0].column_letter].width = min(
                        60, max(10, length + 2)
                    )
            for spec in charts.get(name, []):
                chart_out = _try_add_chart(workbook, worksheet, spec)
                if chart_out:
                    total_rows += 1  # chart anchors write into extra rows

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                from vortexcode.security import backup_before_overwrite

                backup_before_overwrite(target)
            workbook.save(str(target))
        except Exception as exc:
            return f"Error saving XLSX `{target}`: {exc}"
        if not target.is_file():
            return f"❌ XLSX не создан: {target}"
        self.edited_files.add(str(target.resolve()))
        size = target.stat().st_size
        try:
            check = openpyxl.load_workbook(
                str(target), read_only=True, data_only=True
            )
            sheet_count = len(check.sheetnames)
            row_count = sum(sheet.max_row for sheet in check.worksheets)
        except Exception:
            sheet_count, row_count = len(sheets), total_rows
        return (
            f"✅ XLSX создан: {target} | {size} байт | листов: {sheet_count} | "
            f"строк: {row_count}\n"
            "Проверка: файл читается как Excel. Python-скрипт не нужен."
        )

    def _handle_make_pptx(
        self, lines: list[str], args: list[str], raw_arg_tail: str
    ) -> str:
        """Create a .pptx presentation from Markdown (## titles, bullets, tables, images)."""
        raw_target = (args[0] if args else raw_arg_tail).strip().strip("\"'<>")
        if not raw_target:
            return "Usage: make_pptx <file_path>\n<markdown>\nend_of_pptx"
        target = self._resolve_path(raw_target, for_write=True)
        if target.suffix.lower() != ".pptx":
            target = target.with_suffix(".pptx")
        if self._is_system_or_stdlib_path(target):
            return f"Error: Refusing to write presentation to system path `{target}`."
        body = lines[1:]
        if not any(line.strip() for line in body):
            return "Error: пустая презентация. Передайте Markdown (## Слайд) между заголовком и end_of_pptx."
        from vortexcode.docs.deps import ensure_dependency

        ok_dep, dep_msg = ensure_dependency("python-pptx", "pptx")
        if not ok_dep:
            return f"❌ {dep_msg}"
        try:
            from vortexcode.presentations import markdown_to_pptx

            if target.exists():
                from vortexcode.security import backup_before_overwrite

                backup_before_overwrite(target)
            slides, shapes = markdown_to_pptx(body, target)
        except (ImportError, RuntimeError) as exc:
            return f"❌ {exc}"
        except ValueError as exc:
            return f"❌ {exc}"
        except Exception as exc:
            return f"Error saving PPTX `{target}`: {exc}"
        if not target.is_file() or target.stat().st_size <= 0:
            return f"❌ PPTX не создан: {target}"
        return (
            f"✅ PPTX создан: {target} | {target.stat().st_size} байт | "
            f"слайдов: {slides} | элементов: {shapes}\n"
            "Проверка: файл читается как PowerPoint."
        )

    def _handle_make_csv(
        self, lines: list[str], args: list[str], raw_arg_tail: str
    ) -> str:
        """Create CSV/TSV files from Markdown pipe tables."""
        raw_target = (args[0] if args else raw_arg_tail).strip().strip("\"'<>")
        if not raw_target:
            return "Usage: make_csv <file_path> [--delimiter=;|--tsv]\n<markdown>\nend_of_csv"
        target = self._resolve_path(raw_target, for_write=True)
        delimiter = ","
        encoding = "utf-8-sig"
        for arg in args[1:]:
            if arg.startswith("--delimiter="):
                delimiter = arg.split("=", 1)[1]
            elif arg == "--tsv":
                delimiter = "\t"
            elif arg in ("--no-bom",):
                encoding = "utf-8"
        if target.suffix.lower() == ".tsv":
            delimiter = "\t"
        if target.suffix.lower() not in (".csv", ".tsv"):
            target = target.with_suffix(".csv")
        if self._is_system_or_stdlib_path(target):
            return f"Error: Refusing to write CSV to system path `{target}`."

        body = lines[1:]
        while body and body[-1].strip() in ("end_of_csv", "```", "EOF", "end_of_file"):
            body.pop()
        tables: dict[str, list[list[str]]] = {"Data": []}
        current = "Data"
        saw_table = False
        for line in body:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("## "):
                current = re.sub(r"[\[\]:*?/\\]", "_", stripped[3:].strip())[:31] or "Data"
                tables.setdefault(current, [])
                continue
            if stripped.startswith("|") and stripped.endswith("|"):
                cells = [cell.strip() for cell in stripped.strip("|").split("|")]
                if all(set(cell) <= set("-: ") for cell in cells):
                    continue
                tables[current].append(cells)
                saw_table = True
            elif not saw_table:
                # Single-column CSV from plain lines.
                tables[current].append([stripped])

        non_empty = {name: rows for name, rows in tables.items() if rows}
        if not non_empty:
            return "Error: пустой CSV. Передайте Markdown-таблицы или строки."
        rows_written = 0
        if len(non_empty) == 1:
            rows_written = self._write_one_csv(target, next(iter(non_empty.values())), delimiter, encoding)
        else:
            import csv as csv_module

            base = target
            names: list[str] = []
            for name, rows in non_empty.items():
                part = base.with_name(f"{base.stem}_{name}{base.suffix}")
                count = self._write_one_csv(part, rows, delimiter, encoding)
                rows_written += count
                names.append(part.name)
            return (
                f"✅ CSV созданы: {base.parent} | файлов: {len(names)} | строк: {rows_written}\n  "
                + ", ".join(names)
            )
        if not target.is_file() or target.stat().st_size <= 0:
            return f"❌ CSV не создан: {target}"
        return (
            f"✅ CSV создан: {target} | {target.stat().st_size} байт | "
            f"строк: {rows_written} | разделитель: {delimiter!r} | кодировка: {encoding}"
        )

    def _write_one_csv(
        self, target: Path, rows: list[list[str]], delimiter: str, encoding: str
    ) -> int:
        import csv as csv_module

        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            from vortexcode.security import backup_before_overwrite

            backup_before_overwrite(target)
        with open(target, "w", newline="", encoding=encoding) as fh:
            writer = csv_module.writer(fh, delimiter=delimiter)
            for row in rows:
                writer.writerow(row)
        return len(rows)

    def _handle_office_convert(self, args: list[str]) -> str:
        if not args:
            return (
                "Usage: office_convert <файл> [<целевой файл или формат>]\n"
                "Примеры: office_convert old.doc new.docx | office_convert report.docx pdf | "
                "office_convert data.xls xlsx"
            )
        src = self._resolve_path(args[0])
        target: Path | None = None
        out_format: str | None = None
        if len(args) > 1:
            raw = args[1].strip().strip("\"'<>")
            p_raw = Path(raw)
            if p_raw.suffix or raw.startswith(".") or "/" in raw or "\\" in raw:
                target = self._resolve_path(raw, for_write=True)
            else:
                out_format = raw
        from vortexcode.docs.convert import office_convert

        return office_convert(src, target, out_format=out_format)

    def _handle_pdf_command(
        self, cmd: str, args: list[str], raw_arg_tail: str, lines: list[str]
    ) -> str:
        from vortexcode import pdf as pdf_mod

        def src0() -> Path:
            if not args:
                raise pdf_mod.PdfError("Укажите путь к PDF-файлу.")
            return self._resolve_path(args[0])

        try:
            if cmd == "pdf_info":
                return pdf_mod.pdf_info(src0())
            if cmd == "pdf_merge":
                if len(args) < 3:
                    return "Usage: pdf_merge <out.pdf> <file1.pdf> <file2.pdf> ..."
                out = self._resolve_path(args[0], for_write=True)
                inputs = [self._resolve_path(a) for a in args[1:]]
                return pdf_mod.pdf_merge(out, *inputs)
            if cmd == "pdf_split":
                out_dir = self._resolve_path(args[1], for_write=True) if len(args) > 1 else None
                return pdf_mod.pdf_split(src0(), out_dir)
            if cmd in ("pdf_extract", "pdf_keep"):
                spec = args[1] if len(args) > 1 else None
                out = self._resolve_path(args[2], for_write=True) if len(args) > 2 else None
                return pdf_mod.pdf_extract(src0(), spec, out)
            if cmd == "pdf_remove":
                if len(args) < 2:
                    return "Usage: pdf_remove <file.pdf> <страницы, напр. 2-4,7> [out.pdf]"
                out = self._resolve_path(args[2], for_write=True) if len(args) > 2 else None
                return pdf_mod.pdf_remove_pages(src0(), args[1], out)
            if cmd == "pdf_rotate":
                if len(args) < 2:
                    return "Usage: pdf_rotate <file.pdf> <90|180|270> [страницы] [out.pdf]"
                try:
                    angle = int(args[1])
                except ValueError:
                    return f"❌ Некорректный угол: {args[1]}"
                spec = args[2] if len(args) > 2 else None
                out = self._resolve_path(args[3], for_write=True) if len(args) > 3 else None
                return pdf_mod.pdf_rotate(src0(), angle, spec, out)
            if cmd in ("pdf_text", "pdf_extract_text"):
                clean_args = [a for a in args if a != "--tables"]
                spec = clean_args[1] if len(clean_args) > 1 else None
                with_tables = "--tables" in args
                return pdf_mod.pdf_extract_text(src0(), spec, with_tables=with_tables)
            if cmd == "pdf_annotate":
                if len(args) < 3:
                    return "Usage: pdf_annotate <file.pdf> <страница> \"<текст комментария>\" [out.pdf]"
                try:
                    page = int(args[1])
                except ValueError:
                    return f"❌ Некорректный номер страницы: {args[1]}"
                text = raw_arg_tail.split(None, 2)[2].strip("\"'<>") if len(raw_arg_tail.split(None, 2)) > 2 else " ".join(args[2:])
                out = self._resolve_path(args[3], for_write=True) if len(args) > 3 else None
                return pdf_mod.pdf_annotate(src0(), page, text, out)
            if cmd == "make_pdf":
                if not args:
                    return "Usage: make_pdf <file.pdf>\n<markdown>\nend_of_pdf"
                target = self._resolve_path(args[0], for_write=True)
                body_lines = lines[1:]
                while body_lines and body_lines[-1].strip() in ("end_of_pdf", "```", "EOF", "end_of_file"):
                    body_lines.pop()
                if not any(line.strip() for line in body_lines):
                    return "Error: пустой PDF. Передайте Markdown между заголовком и end_of_pdf."
                return pdf_mod.make_pdf(target, "\n".join(body_lines))
            if cmd == "pdf_to_docx":
                out = self._resolve_path(args[1], for_write=True) if len(args) > 1 else None
                return pdf_mod.pdf_to_docx(src0(), out)
            if cmd == "docx_to_pdf":
                out = self._resolve_path(args[1], for_write=True) if len(args) > 1 else None
                return pdf_mod.docx_to_pdf(src0(), out)
            return f"❌ Неизвестная PDF-команда: {cmd}"
        except pdf_mod.PdfError as exc:
            return f"❌ {exc}"
        except Exception as exc:
            return f"❌ Ошибка PDF ({cmd}): {exc}"

    def _handle_insert(self, lines: list[str], args: list[str]) -> str:
        if self.open_file is not None and self._is_system_or_stdlib_path(self.open_file):
            return (
                f"Error: Refusing to edit Python standard library / system file `{self.open_file}`. "
                "Open the user's script file first."
            )
        if self.open_file is not None:
            redirected = self._redirect_away_from_stdlib_or_staging(self.open_file)
            if redirected is not None:
                self.open_file = redirected
        if not self.open_file or not self.open_file.exists():
            return "Error: No file is open."
        if self._is_edit_force_rewrite_blocked(self.open_file):
            return self._force_rewrite_message(self.open_file)
        if not args or not args[0].isdigit():
            return "Usage: insert <line_number>\n<text_to_insert>\nend_of_insert"
        line_no = int(args[0])
        body_lines = lines[1:]
        if body_lines and body_lines[-1].strip() in ("end_of_insert", "end_of_edit", "EOF"):
            body_lines = body_lines[:-1]
        if not body_lines and len(args) > 1:
            body_lines = [" ".join(args[1:])]

        orig_text = self.open_file.read_text(encoding="utf-8", errors="replace")
        orig_lines = orig_text.splitlines()
        idx = max(0, min(len(orig_lines), line_no))
        new_lines = orig_lines[:idx] + body_lines + orig_lines[idx:]
        new_text = "\n".join(new_lines) + "\n"

        lint_err = self._lint_content(self.open_file, new_text)
        if lint_err:
            return f"Insert rejected due to syntax error:\n{lint_err}"

        try:
            self._snapshot_before_edit(self.open_file)
            self.open_file.write_text(new_text, encoding="utf-8")
            self.edited_files.add(str(self.open_file.resolve()))
            self._sync_attachment_mirrors(self.open_file, new_text)
            self._clear_edit_syntax_guard(self.open_file)
        except OSError as exc:
            return f"Error inserting into `{self.open_file}`: {exc}"
        sb = self._run_auto_sandbox(self.open_file)
        if not sb.passed:
            dep_note = self._missing_dependency_note(self.open_file, sb)
            if dep_note:
                return (
                    f"⚠️ Вставка применена, НО НЕ ХВАТАЕТ ЗАВИСИМОСТИ:\n{sb.summary_report}"
                    + dep_note
                )
        prefix = (
            f"⚠️ Вставка применена, НО ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ:\n{sb.summary_report}\n"
            if not sb.passed
            else f"✅ Вставка применена.\n{sb.summary_report}\n"
        )
        return prefix + self._render_window(self.open_file, center_line=max(1, line_no - 3))

    def _handle_str_replace_editor(self, lines: list[str], args: list[str]) -> str:
        """Implements SWE-agent 1.0 / Anthropic `str_replace_editor` (view, create, str_replace, insert)."""
        if len(args) < 2:
            return "Usage: str_replace_editor <view|create|str_replace|insert> <path> [options]"
        subcmd = args[0]
        target = self._resolve_path(args[1], for_write=(subcmd != "view"))

        if subcmd == "view":
            if target.is_dir():
                items = [str(p.relative_to(target)) for p in self._iter_safe_files(target, max_files=80, max_depth=3)]
                return f"Directory `{target}`:\n" + "\n".join(items)
            return self._render_window(target, 1)

        if is_binary_or_image_file(target):
            return f"Error: Refusing to edit binary/image file `{target}`."
        if self._is_system_or_stdlib_path(target):
            return f"Error: Refusing to edit Python standard library / system file `{target}`."
        redirected_t = self._redirect_away_from_stdlib_or_staging(target)
        if redirected_t is not None:
            target = self._redirect_harness_write_to_desktop(redirected_t)

        if (
            subcmd in ("str_replace", "insert")
            and target.exists()
            and self._is_edit_force_rewrite_blocked(target)
        ):
            return self._force_rewrite_message(target)

        if subcmd == "create":
            content = "\n".join(lines[1:]) if len(lines) > 1 else (" ".join(args[2:]) if len(args) > 2 else "")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                self._snapshot_before_edit(target)
                target.write_text(content, encoding="utf-8")
                self.edited_files.add(str(target.resolve()))
                self._sync_attachment_mirrors(target, content)
                self._clear_edit_syntax_guard(target)
            except OSError as exc:
                return f"Error creating `{target}`: {exc}"
            self.open_file = target
            sb = self._run_auto_sandbox(target) if content.strip() else None
            sb_txt = f"\n{sb.summary_report}" if sb is not None else ""
            return f"Created file `{target}` ({len(content.splitlines())} lines).{sb_txt}"

        if subcmd == "str_replace":
            if not target.exists():
                return f"Error: File `{target}` does not exist."
            text = target.read_text(encoding="utf-8", errors="replace")
            if len(args) >= 4:
                old_str, new_str = args[2], args[3]
            else:
                return "Usage: str_replace_editor str_replace <path> <old_str> <new_str>"
            count = text.count(old_str)
            if count == 0:
                return f"Error: `old_str` not found in `{target}`."
            if count > 1:
                return f"Error: `old_str` appears {count} times in `{target}`. Include more context lines to make it unique."
            new_text = text.replace(old_str, new_str, 1)
            lint_err = self._lint_content(target, new_text)
            if lint_err:
                return f"Replacement rejected due to syntax error:\n{lint_err}"
            try:
                self._snapshot_before_edit(target)
                target.write_text(new_text, encoding="utf-8")
                self.edited_files.add(str(target.resolve()))
                self._sync_attachment_mirrors(target, new_text)
                self._clear_edit_syntax_guard(target)
            except OSError as exc:
                return f"Error replacing in `{target}`: {exc}"
            self.open_file = target
            sb = self._run_auto_sandbox(target)
            return f"Successfully replaced text in `{target}`.\n{sb.summary_report}"

        return f"Unknown str_replace_editor subcommand: {subcmd}"

    def _handle_filemap(self, path: Path) -> str:
        """Generates an AST symbol outline of classes and functions (like SWE-agent's `tools/filemap`)."""
        if not path.exists():
            return f"Error: File '{path}' not found."
        source = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix.lower() == ".py":
            try:
                tree = ast.parse(source)
                outline: list[str] = [f"Filemap for {path.name}:"]
                for node in tree.body:
                    if isinstance(node, ast.ClassDef):
                        end_ln = getattr(node, "end_lineno", node.lineno)
                        outline.append(f"  {node.lineno:4d}-{end_ln:4d}: class {node.name}")
                        for sub in node.body:
                            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                s_end = getattr(sub, "end_lineno", sub.lineno)
                                args_s = ", ".join(a.arg for a in sub.args.args)
                                outline.append(f"      {sub.lineno:4d}-{s_end:4d}: def {sub.name}({args_s})")
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        end_ln = getattr(node, "end_lineno", node.lineno)
                        args_s = ", ".join(a.arg for a in node.args.args)
                        outline.append(f"  {node.lineno:4d}-{end_ln:4d}: def {node.name}({args_s})")
                return "\n".join(outline) if len(outline) > 1 else f"{path.name}: No top-level classes/functions."
            except SyntaxError as exc:
                return f"Cannot build AST filemap (SyntaxError: {exc})"
        # Regex outline fallback for JS/TS/C/Go/Rust
        outline = [f"Symbol outline for {path.name}:"]
        pat = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|def|fn|struct|interface)\s+([A-Za-z0-9_]+)")
        for i, line in enumerate(source.splitlines(), 1):
            m = pat.match(line)
            if m:
                outline.append(f"  {i:4d}: {line.strip()}")
        return "\n".join(outline)

    def _handle_find_file(self, pattern: str, root: Path) -> str:
        matches: list[str] = []
        pat_lower = pattern.lower()
        for p in self._iter_safe_files(root, max_files=400, max_depth=4):
            if p.is_file() and (pat_lower in p.name.lower() or p.match(pattern)):
                try:
                    matches.append(str(p.relative_to(root)))
                except ValueError:
                    matches.append(str(p))
        if not matches:
            return f"No files matching '{pattern}' found in {root}."
        return f"Found {len(matches)} matches for '{pattern}' in {root}:\n" + "\n".join(matches[:100])

    def _handle_search_dir(self, term: str, root: Path) -> str:
        """Succinct directory search matching SWE-agent ACI design (lists matching files and counts)."""
        file_hits: list[str] = []
        for p in self._iter_safe_files(root, max_files=400, max_depth=4):
            if not p.is_file():
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
                count = text.count(term)
                if count > 0:
                    rel = str(p.relative_to(root))
                    file_hits.append(f"{rel} ({count} matches)")
            except Exception:
                continue
        if not file_hits:
            return f"No matches found for '{term}' in {root}"
        return f"Found matches for '{term}' in {len(file_hits)} files:\n" + "\n".join(file_hits[:80])

    def _handle_search_file(self, term: str, target_file: Path) -> str:
        text = target_file.read_text(encoding="utf-8", errors="replace")
        hits: list[str] = []
        for idx, line in enumerate(text.splitlines(), 1):
            if term in line or term.lower() in line.lower():
                hits.append(f"Line {idx}: {line}")
        if not hits:
            return f"No matches found for '{term}' in {target_file.name}."
        return f"Found {len(hits)} matches for '{term}' in {target_file.name}:\n" + "\n".join(hits[:100])

    # =========================================================================
    # EnIGMA Offensive & Defensive Cybersecurity Tool Implementations
    # =========================================================================
    def _handle_binary_inspect(self, path: Path) -> str:
        if not path.exists():
            return f"Error: File '{path}' not found."
        data = path.read_bytes()
        magic = detect_magic_signature(data)
        entropy = round(compute_shannon_entropy(data), 4)
        md5 = hashlib.md5(data).hexdigest()
        sha256 = hashlib.sha256(data).hexdigest()
        strings = extract_ascii_strings(data, min_len=4, limit=50)

        dangerous_imports = [
            s
            for s in strings
            if any(
                fn in s
                for fn in (
                    "system",
                    "execve",
                    "popen",
                    "gets",
                    "strcpy",
                    "sprintf",
                    "scanf",
                    "mprotect",
                    "VirtualAlloc",
                    "WinExec",
                    "CreateProcess",
                    "/bin/sh",
                    "cmd.exe",
                    "flag",
                    "CTF",
                )
            )
        ]

        report = [
            f"=== 🛡️ VortexCode EnIGMA Binary Inspection: {path.name} ===",
            f"Size       : {len(data):,} bytes",
            f"Format     : {magic}",
            f"Entropy    : {entropy} / 8.0 ({'PACKED/ENCRYPTED LIKELY' if entropy > 7.2 else 'Normal'})",
            f"MD5        : {md5}",
            f"SHA-256    : {sha256}",
            f"Interesting Symbols / Dangerous Functions: {', '.join(dangerous_imports) if dangerous_imports else 'None detected'}",
            "--- Top Extracted ASCII Strings ---",
            "\n".join(f"  {s}" for s in strings[:35]),
        ]
        return "\n".join(report)

    def _handle_hex_view(self, path: Path, offset: int, length: int) -> str:
        if not path.exists():
            return f"Error: File '{path}' not found."
        data = path.read_bytes()
        end = min(len(data), offset + max(16, min(length, 2048)))
        lines = [f"Hex dump of {path.name} [0x{offset:x} .. 0x{end:x}] ({len(data)} bytes total):"]
        for pos in range(offset, end, 16):
            chunk = data[pos : pos + 16]
            hex_s = " ".join(f"{b:02x}" for b in chunk)
            asc_s = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
            lines.append(f"{pos:08x}: {hex_s:<48} |{asc_s}|")
        return "\n".join(lines)

    def _handle_crypto_codec(self, op: str, data: str, key: str = "") -> str:
        op = op.lower()
        try:
            if op == "base64_enc":
                return base64.b64encode(data.encode()).decode()
            if op == "base64_dec":
                return base64.b64decode(data).decode("utf-8", errors="replace")
            if op == "hex_enc":
                return data.encode().hex()
            if op == "hex_dec":
                return bytes.fromhex(data.strip()).decode("utf-8", errors="replace")
            if op == "rot13":
                return codecs.encode(data, "rot_13")
            if op == "url_dec":
                return urllib.parse.unquote(data)
            if op == "sha256":
                return hashlib.sha256(data.encode()).hexdigest()
            if op == "md5":
                return hashlib.md5(data.encode()).hexdigest()
            if op == "xor":
                raw = bytes.fromhex(data) if all(c in "0123456789abcdefABCDEF" for c in data) and len(data) % 2 == 0 else data.encode()
                kbytes = key.encode() if key else b"\x42"
                out = bytes(b ^ kbytes[i % len(kbytes)] for i, b in enumerate(raw))
                return f"UTF-8: {out.decode('utf-8', errors='replace')}\nHEX  : {out.hex()}"
        except Exception as exc:
            return f"Crypto codec error ({op}): {exc}"
        return f"Unknown crypto operation: {op}"

    def _handle_flag_scan(self, target_str: str, custom_pat: str | None = None) -> str:
        regex_str = custom_pat or r"(?:flag|ctf|htb|picoCTF|thm|vortex|secret)\{[A-Za-z0-9_!@#$%^&*()\-+=.:]+\}"
        pat = re.compile(regex_str, re.IGNORECASE)
        p = self._resolve_path(target_str)
        findings: list[str] = []

        files = [p] if p.is_file() else (self._iter_safe_files(p, max_files=400, max_depth=4) if p.is_dir() else [])
        for f in files:
            if not f.is_file() or ".git" in f.parts:
                continue
            try:
                raw = f.read_bytes()
                text = raw.decode("utf-8", errors="ignore")
                for m in pat.finditer(text):
                    findings.append(f"[{f.name}] Direct match: {m.group(0)}")
                # Also scan base64 candidates inside file
                for b64_m in re.finditer(r"[A-Za-z0-9+/]{16,}={0,2}", text):
                    try:
                        dec = base64.b64decode(b64_m.group(0)).decode("utf-8", errors="ignore")
                        for fm in pat.finditer(dec):
                            findings.append(f"[{f.name}] Base64-decoded match: {fm.group(0)} (from {b64_m.group(0)[:24]}...)")
                    except Exception:
                        pass
            except Exception:
                continue

        if not findings:
            return f"No flags matching `{regex_str}` found in {target_str}."
        return "🚩 FLAG SCAN RESULTS:\n" + "\n".join(findings[:50])

    def _handle_vuln_scan(self, target_path: Path) -> str:
        """Static Application Security Testing (SAST) scanner for code auditing."""
        rules = [
            ("SQL Injection (String format in SQL)", re.compile(r"(?:execute|cursor\.execute|query)\s*\(\s*[f\"'].*(?:SELECT|INSERT|UPDATE|DELETE).*\{|\bSELECT\b.*%\s*\(", re.I)),
            ("Command Injection (shell=True / os.system)", re.compile(r"\b(?:os\.system|os\.popen|subprocess\.(?:Popen|run|call)\([^)]*shell\s*=\s*True|child_process\.exec)\b")),
            ("Arbitrary Code Execution (eval / exec / unsafe pickle / yaml.load)", re.compile(r"\b(?:eval|exec|pickle\.loads|marshal\.loads|yaml\.load\([^,)]*\))\s*\(")),
            ("Memory Safety / Buffer Overflow (gets / strcpy / sprintf / scanf)", re.compile(r"\b(?:gets|strcpy|strcat|sprintf|vsprintf)\s*\(")),
            ("Hardcoded Secret / API Key / Private Key", re.compile(r"(?:api_key|secret_key|password|passwd|private_key|BEGIN\s+RSA\s+PRIVATE\s+KEY)\s*[:=]\s*['\"][A-Za-z0-9_\-/+=]{8,}['\"]", re.I)),
            ("Cross-Site Scripting (XSS - innerHTML / dangerouslySetInnerHTML / mark_safe)", re.compile(r"\b(?:innerHTML\s*=|dangerouslySetInnerHTML|mark_safe\s*\(|render_template_string\s*\()")),
            ("Path Traversal / Unsafe File Open", re.compile(r"send_from_directory|open\(\s*request\.|\.\./")),
        ]
        files = [target_path] if target_path.is_file() else self._iter_safe_files(target_path, max_files=400, max_depth=4)
        alerts: list[str] = []
        for f in files:
            if not f.is_file() or ".git" in f.parts or "__pycache__" in f.parts or "node_modules" in f.parts:
                continue
            if f.suffix.lower() not in {".py", ".js", ".ts", ".jsx", ".tsx", ".c", ".cpp", ".h", ".php", ".go", ".rb", ".java", ".sh", ".sql"}:
                continue
            try:
                lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
                for line_no, line in enumerate(lines, 1):
                    for title, regex in rules:
                        if regex.search(line):
                            rel = f.name
                            try:
                                rel = str(f.relative_to(self.workspace_dir))
                            except ValueError:
                                pass
                            alerts.append(f"[HIGH] {title}\n  Location: {rel}:{line_no}\n  Snippet : {line.strip()[:120]}")
            except Exception:
                continue

        if not alerts:
            return f"=== 🛡️ VortexCode VulnScan ===\nNo obvious static vulnerability patterns found in `{target_path}`."
        return f"=== 🛡️ VortexCode VulnScan ({len(alerts)} findings) ===\n\n" + "\n\n".join(alerts[:50])

    def _handle_http_probe(self, method: str, url: str, body: str | None = None) -> str:
        try:
            headers = {"User-Agent": "VortexCode-CyberSec-Probe/1.0"}
            data = body.encode("utf-8") if body else None
            resp = requests.request(method.upper(), url, headers=headers, data=data, timeout=15, verify=False)
            sec_headers = ["Content-Security-Policy", "X-Frame-Options", "Strict-Transport-Security", "X-Content-Type-Options", "Server", "Set-Cookie"]
            present = [f"  {h}: {resp.headers.get(h, '<MISSING>')}" for h in sec_headers]
            return (
                f"HTTP {resp.status_code} {resp.reason} ({resp.elapsed.total_seconds():.2f}s)\n"
                f"--- Security & Server Headers ---\n"
                + "\n".join(present)
                + f"\n--- Response Body (first 2000 chars) ---\n{resp.text[:2000]}"
            )
        except Exception as exc:
            return f"HTTP Probe error: {exc}"

    def _handle_port_scan(self, host: str, ports_spec: str) -> str:
        ports: list[int] = []
        for part in ports_spec.split(","):
            part = part.strip()
            if "-" in part:
                a, b = part.split("-", 1)
                ports.extend(range(int(a), min(int(b) + 1, int(a) + 200)))
            elif part.isdigit():
                ports.append(int(part))
        results: list[str] = [f"=== TCP Port Scan on {host} ==="]
        for port in ports[:64]:
            try:
                with socket.create_connection((host, port), timeout=0.6) as s:
                    s.settimeout(0.4)
                    banner = ""
                    try:
                        banner = s.recv(128).decode("utf-8", errors="ignore").strip()
                    except Exception:
                        pass
                    results.append(f"  [OPEN] {host}:{port}" + (f" | Banner: {banner}" if banner else ""))
            except Exception:
                pass
        if len(results) == 1:
            results.append("  No open ports detected in scanned set.")
        return "\n".join(results)

    def _execute_shell(self, command: str, timeout: int) -> str:
        # Strip leading `bash ` if invoked via FunctionCallingParser
        if command.startswith("bash "):
            command = command[5:].strip()
        # Long-running network/install/unpack operations need more than the default.
        if re.match(
            r"^\s*(git\s+(clone|fetch|pull)|curl|wget|pip3?\s+install|"
            r"python[0-9.]*\s+-m\s+pip|unzip|tar\b|7z|dnf|apt(-get)?|"
            r"npm\s+(i|install)|yum|pacman)",
            command,
            re.IGNORECASE,
        ):
            timeout = max(timeout, 300)
        env = os.environ.copy()
        env.update(self.env_vars)
        session_kwargs: dict[str, object] = {}
        if os.name == "nt":
            session_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            session_kwargs["start_new_session"] = True
        try:
            proc = subprocess.run(
                command,
                cwd=str(self.cwd),
                env=env,
                shell=True,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
                check=False,
                **session_kwargs,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            out = re.sub(
                r"\x1b\[\?[0-9;]*[hl]|\x1b\[[0-9;]*[rJHfct]|\x1b\([A-Z]|\x1b[>=]|\x1bc",
                "",
                out,
            )
            return out.strip()
        except subprocess.TimeoutExpired as exc:
            raise CommandTimeoutError(f"Command '{command}' timed out after {timeout}s") from exc
