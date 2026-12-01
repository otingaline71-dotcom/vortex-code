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

BINARY_OR_IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff",
    ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".pyc", ".pyd", ".class",
    ".gguf", ".safetensors", ".pt", ".pth", ".onnx",
    ".mp3", ".mp4", ".wav", ".avi", ".mkv", ".mov",
    ".sqlite", ".db", ".pcap", ".pcapng",
}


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
        self._started = False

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

    def _resolve_path(self, raw_path: str, for_write: bool = False) -> Path:
        cleaned = raw_path.strip().strip("'\"<>")
        p = Path(cleaned)
        if self._is_system_or_stdlib_path(self.cwd) or self.cwd == self.harness_root:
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

    def _lint_content(self, path: Path, content: str) -> str | None:
        suffix = path.suffix.lower()
        if suffix == ".py":
            try:
                ast.parse(content, filename=str(path))
            except SyntaxError as exc:
                return f"Python SyntaxError at line {exc.lineno}, col {exc.offset}: {exc.msg}\n  {exc.text or ''}"
        elif suffix == ".json":
            try:
                json.loads(content)
            except Exception as exc:
                return f"JSON SyntaxError: {exc}"
        return None

    # =========================================================================
    # Main Command Dispatcher (ACI + CyberSec + Modular Plugins + Shell)
    # =========================================================================
    def communicate(self, action: str, timeout: int | None = None) -> str:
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

        if cmd in ("write_file", "create_file", "save_file"):
            if not args:
                return "Usage: write_file <filename>\n<content>\nend_of_file"
            force_overwrite = "--overwrite" in args
            filtered_args = [a for a in args if a != "--overwrite"]
            if not filtered_args:
                return "Usage: write_file [--overwrite] <filename>\n<content>\nend_of_file"
            raw_target = re.sub(r"(?:^|\s)--overwrite(?=\s|$)", " ", raw_arg_tail).strip().strip("\"'<>")
            p = self._resolve_path(raw_target or filtered_args[0], for_write=True)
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

            inherit_note = ""
            inh_cfg = getattr(self.plugins_settings, "code_inheritance", None)
            inh_plugin = self.plugin_manager.get("code_inheritance")
            inh_enabled = bool(inh_cfg and inh_cfg.enabled and (inh_plugin is None or inh_plugin.enabled))
            if (
                p.suffix.lower() == ".py"
                and inh_enabled
                and not force_overwrite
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
                        self.last_sandbox_passed = False
                        self.last_sandbox_report = inh_res.syntax_error
                        return (
                            f"❌ ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ (синтаксис в {p.name}, родительский файл не тронут):\n"
                            f"{inh_res.syntax_error}\nИсправьте синтаксис и выполните `write_file \"{p}\"` ещё раз."
                        )
                    content = inh_res.code
                    if inh_res.inherited_symbols or inh_res.overridden_symbols or inh_res.repairs_applied:
                        inherit_note = f"\n{inh_res.format_summary()}"

            lint_err = self._lint_content(p, content)
            if lint_err:
                self.last_sandbox_passed = False
                self.last_sandbox_report = lint_err
                return f"❌ ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ (синтаксис в {p.name}):\n{lint_err}\nИсправьте синтаксис и выполните `write_file \"{p}\"` ещё раз."
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                self._snapshot_before_edit(p)
                p.write_text(content, encoding="utf-8")
                self.edited_files.add(str(p.resolve()))
                self._sync_attachment_mirrors(p, content)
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
                err_center = sb.first_error_line or 1
                return (
                    f"⚠️ Файл `{p}` записан ({len(content.splitlines())} строк), НО ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ:{inherit_note}\n"
                    f"{sb.summary_report}\n\n"
                    + self._render_compact_snippet(p, center_line=err_center, radius=12)
                )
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
            ctx_s = max(1, start_line - 5)
            ctx_e = min(len(orig_lines), end_line + 5)
            local_ctx = "\n".join(f"{i}:{orig_lines[i - 1]}" for i in range(ctx_s, ctx_e + 1)) if orig_lines else "(empty file)"
            return (
                f"Your edit to `{self.open_file}` (lines {start_line}:{end_line}) was NOT applied because it introduced a syntax error:\n"
                f"{lint_err}\n"
                f"Current lines {ctx_s}:{ctx_e} in `{self.open_file}`:\n"
                f"{local_ctx}\n"
                f"Please fix the line numbers/indentation, OR replace the entire file cleanly using:\n"
                f"write_file \"{self.open_file}\"\n<full valid code>\nend_of_file\n\n"
                + self._render_window(self.open_file, center_line=max(1, start_line - 5))
            )

        try:
            self._snapshot_before_edit(self.open_file)
            self.open_file.write_text(new_text, encoding="utf-8")
            self.edited_files.add(str(self.open_file.resolve()))
            self._sync_attachment_mirrors(self.open_file, new_text)
        except OSError as exc:
            return f"Error writing file `{self.open_file}`: {exc}\nPlease choose a valid file path to edit."
        sb = self._run_auto_sandbox(self.open_file)
        if not sb.passed:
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
        except OSError as exc:
            return f"Error inserting into `{self.open_file}`: {exc}"
        sb = self._run_auto_sandbox(self.open_file)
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

        if subcmd == "create":
            content = "\n".join(lines[1:]) if len(lines) > 1 else (" ".join(args[2:]) if len(args) > 2 else "")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                self._snapshot_before_edit(target)
                target.write_text(content, encoding="utf-8")
                self.edited_files.add(str(target.resolve()))
                self._sync_attachment_mirrors(target, content)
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
