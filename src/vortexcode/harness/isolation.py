"""
Isolated Workspace Execution, Snapshot Rollback, Git Worktree Sandbox, Unified Diff Applier,
and Security Sink Gate (DeepSeek Harness pattern).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

IsolationMode = Literal["git_worktree", "snapshot", "none"]


_WRITE_LIKE_PREFIXES = (
    "write_file ",
    "create_file ",
    "save_file ",
    "edit ",
    "insert ",
    "create ",
    "str_replace_editor ",
)

_DANGEROUS_SINK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Destructive filesystem wipe", re.compile(r"(?:^|[;&|\s])rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(?:\s|$|\*)", re.I)),
    ("Raw disk format / overwrite", re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|dd\s+if=.*of=/dev/|wipefs)\b", re.I)),
    ("Fork bomb", re.compile(r":\(\)\s*\{\s*:\|\:&\s*\}\s*;:")),
    ("Host shutdown / reboot", re.compile(r"(?:^|[;&|\s])(?:shutdown|reboot|poweroff|halt)(?:\s|$)", re.I)),
    (
        "Loopback control-plane escalation (DeepSeek CVE-2026-82533 guard)",
        re.compile(
            r"(?:curl|wget|fetch|http|python[0-9.]*\s+-c|powershell|invoke-webrequest)"
            r"[^\n]*(?:127\.0\.0\.1|localhost):8765/api/(?:plugins|colab/register|agent|harness)",
            re.I,
        ),
    ),
]


def check_command_sink_safety(command: str) -> tuple[bool, str]:
    """
    Validate an incoming ACI/shell command against dangerous system sinks and
    loopback control-plane bypass attempts before execution.
    """
    raw = (command or "").strip()
    if not raw:
        return True, ""

    low = raw.lower()
    # For multiline file-writing ACI commands, check only the header line (target path)
    # so writing normal source code or tests mentioning localhost URLs is never blocked.
    if low.startswith(_WRITE_LIKE_PREFIXES):
        target_check = raw.splitlines()[0]
    else:
        target_check = raw

    for label, pattern in _DANGEROUS_SINK_PATTERNS:
        if pattern.search(target_check):
            return False, f"🛡️ Sink Security Gate blocked action ({label}): `{target_check[:140]}`"

    return True, ""


def _safe_rel_path(workspace: Path, raw_path: str) -> Path:
    clean = raw_path.strip().strip("\"'")
    if clean.startswith(("a/", "b/")):
        clean = clean[2:]
    clean = clean.lstrip("/")
    dest = (workspace / clean).resolve()
    ws_res = workspace.resolve()
    if dest != ws_res and ws_res not in dest.parents:
        raise ValueError(f"Unsafe diff target outside workspace: {raw_path}")
    return dest


def _apply_unified_diff_python(workspace: Path, diff_text: str) -> list[Path]:
    """Pure-Python unified diff applier for non-git directories or fallback."""
    lines = diff_text.splitlines()
    idx = 0
    changed: list[Path] = []
    hunk_re = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")

    while idx < len(lines):
        line = lines[idx]
        if line.startswith("--- "):
            old_path_s = line[4:].split("\t", 1)[0].strip()
            idx += 1
            if idx >= len(lines) or not lines[idx].startswith("+++ "):
                continue
            new_path_s = lines[idx][4:].split("\t", 1)[0].strip()
            idx += 1

            is_delete = new_path_s == "/dev/null"
            target_s = old_path_s if is_delete else new_path_s
            target = _safe_rel_path(workspace, target_s)

            hunks: list[tuple[int, int, list[str]]] = []
            while idx < len(lines) and not lines[idx].startswith(("--- ", "diff --git ")):
                m = hunk_re.match(lines[idx])
                if not m:
                    idx += 1
                    continue
                old_start = int(m.group(1))
                old_count = int(m.group(2)) if m.group(2) is not None else 1
                idx += 1
                hunk_body: list[str] = []
                while idx < len(lines) and not lines[idx].startswith(("@@ ", "--- ", "diff --git ")):
                    if lines[idx].startswith(("\\ No newline at end of file",)):
                        idx += 1
                        continue
                    hunk_body.append(lines[idx])
                    idx += 1
                hunks.append((old_start, old_count, hunk_body))

            if is_delete:
                if target.exists():
                    target.unlink()
                    changed.append(target)
                continue

            orig_lines = (
                target.read_text(encoding="utf-8", errors="replace").splitlines()
                if target.exists()
                else []
            )
            result_lines = list(orig_lines)
            offset = 0
            for old_start, old_count, hunk_body in hunks:
                start_pos = max(0, (old_start - 1 if old_start > 0 else 0) + offset)
                expected_old = [ln[1:] for ln in hunk_body if ln.startswith((" ", "-"))]
                new_chunk = [ln[1:] for ln in hunk_body if ln.startswith((" ", "+"))]

                # Verify alignment or fuzzy search within +-12 lines
                slice_end = start_pos + len(expected_old)
                matched_pos = None
                if expected_old and result_lines[start_pos:slice_end] == expected_old:
                    matched_pos = start_pos
                elif not expected_old:
                    matched_pos = start_pos
                else:
                    for delta in range(-12, 13):
                        cand = start_pos + delta
                        if cand < 0 or cand + len(expected_old) > len(result_lines):
                            continue
                        if result_lines[cand : cand + len(expected_old)] == expected_old:
                            matched_pos = cand
                            break
                if matched_pos is None:
                    raise ValueError(
                        f"Patch hunk failed to apply cleanly on `{target.name}` near line {old_start}"
                    )
                result_lines = (
                    result_lines[:matched_pos]
                    + new_chunk
                    + result_lines[matched_pos + len(expected_old) :]
                )
                offset += len(new_chunk) - len(expected_old)

            target.parent.mkdir(parents=True, exist_ok=True)
            new_text = "\n".join(result_lines) + ("\n" if result_lines else "")
            target.write_text(new_text, encoding="utf-8")
            changed.append(target)
        else:
            idx += 1

    if not changed:
        raise ValueError("No valid unified diff hunks found in patch.")
    return changed


def apply_unified_diff(workspace: Path, diff_text: str) -> list[Path]:
    """
    Apply a unified diff patch cleanly inside `workspace`.
    Prefers `git apply` when inside a git repo, falling back to pure-Python unified diff patching.
    """
    ws = Path(workspace).resolve()
    clean_diff = (diff_text or "").strip("\r\n") + "\n"
    if not clean_diff.strip():
        raise ValueError("Empty patch provided.")

    if (ws / ".git").exists() and shutil.which("git"):
        try:
            proc = subprocess.run(
                ["git", "apply", "--whitespace=nowarn", "-"],
                input=clean_diff,
                cwd=str(ws),
                capture_output=True,
                text=True,
                timeout=15,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0:
                touched: list[Path] = []
                for line in clean_diff.splitlines():
                    if line.startswith("+++ ") and line[4:].strip() != "/dev/null":
                        raw = line[4:].split("\t", 1)[0].strip()
                        try:
                            touched.append(_safe_rel_path(ws, raw))
                        except Exception:
                            pass
                return touched
        except Exception:
            pass

    return _apply_unified_diff_python(ws, clean_diff)


@dataclass
class _SnapshotRecord:
    original_files: dict[str, bytes] = field(default_factory=dict)
    created_files: set[str] = field(default_factory=set)


class IsolatedWorkspace:
    """
    Provides reversible isolated execution for patches and verification runs:
    - `git_worktree`: creates a temporary detached `git worktree` and syncs back on commit.
    - `snapshot`: tracks pre-edit file bytes and newly created files for atomic rollback.
    - `none`: executes directly in place without rollback state.
    """

    def __init__(
        self,
        workspace: Path,
        mode: IsolationMode = "snapshot",
        checkpoint_id: str | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.requested_mode: IsolationMode = mode
        self.active_mode: IsolationMode = mode
        self.checkpoint_id = checkpoint_id or f"chk_{int(os.getpid())}_{uuid.uuid4().hex[:8]}"
        self.active_dir: Path = self.workspace
        self._worktree_dir: Path | None = None
        self._snapshot = _SnapshotRecord()
        self._baseline_mtimes: dict[str, float] = {}
        self._prepared = False

    def _has_git_head(self) -> bool:
        if not (self.workspace / ".git").exists() or not shutil.which("git"):
            return False
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.workspace), "rev-parse", "--verify", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                encoding="utf-8",
                errors="replace",
            )
            return proc.returncode == 0
        except Exception:
            return False

    def prepare(self, target_files: list[Path] | None = None) -> Path:
        if self._prepared:
            return self.active_dir

        if self.requested_mode == "git_worktree":
            if self._has_git_head():
                wt_base = Path(tempfile.mkdtemp(prefix="vortex_wt_"))
                wt_dir = wt_base / "repo"
                try:
                    proc = subprocess.run(
                        ["git", "-C", str(self.workspace), "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                        capture_output=True,
                        text=True,
                        timeout=20,
                        encoding="utf-8",
                        errors="replace",
                    )
                    if proc.returncode == 0 and wt_dir.exists():
                        self._worktree_dir = wt_dir
                        self.active_dir = wt_dir.resolve()
                        self.active_mode = "git_worktree"
                        self._sync_dirty_changes_into_worktree()
                        self._snapshot_worktree_mtimes()
                        self._prepared = True
                        return self.active_dir
                except Exception:
                    shutil.rmtree(wt_base, ignore_errors=True)
            # Graceful fallback when workspace is not a git repo with HEAD
            self.active_mode = "snapshot"

        if self.active_mode == "snapshot":
            for tf in target_files or []:
                self.snapshot_file(tf)
        self._prepared = True
        return self.active_dir

    def _sync_dirty_changes_into_worktree(self) -> None:
        if not self._worktree_dir:
            return
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.workspace), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=10,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0:
                return
            for line in proc.stdout.splitlines():
                if len(line) < 4:
                    continue
                status_code = line[:2]
                rel_p = line[3:].strip().strip('"')
                if " -> " in rel_p:
                    rel_p = rel_p.split(" -> ", 1)[1].strip().strip('"')
                if rel_p.startswith((".vortex_verify/", ".vortex_memory/", ".venv/", ".git/")):
                    continue
                src = self.workspace / rel_p
                dst = self._worktree_dir / rel_p
                if "D" in status_code and not src.exists():
                    if dst.exists():
                        dst.unlink()
                elif src.exists() and src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        except Exception:
            pass

    def _snapshot_worktree_mtimes(self) -> None:
        if not self._worktree_dir:
            return
        skip = {".git", ".venv", "__pycache__", ".vortex_verify", ".vortex_memory", "node_modules"}
        for root, dirs, files in os.walk(self._worktree_dir):
            dirs[:] = [d for d in dirs if d not in skip]
            for fn in files:
                p = Path(root) / fn
                try:
                    rel = str(p.relative_to(self._worktree_dir))
                    self._baseline_mtimes[rel] = p.stat().st_mtime_ns
                except Exception:
                    pass

    def snapshot_file(self, path: str | Path) -> None:
        if self.active_mode != "snapshot":
            return
        p = Path(path)
        if not p.is_absolute():
            p = (self.active_dir / p).resolve()
        else:
            p = p.resolve()
        key = str(p)
        if key in self._snapshot.original_files or key in self._snapshot.created_files:
            return
        if p.exists() and p.is_file():
            try:
                self._snapshot.original_files[key] = p.read_bytes()
            except Exception:
                pass
        else:
            self._snapshot.created_files.add(key)

    def commit_to_workspace(self) -> list[Path]:
        """Promote verified changes from `git_worktree` back into `workspace` and clean up."""
        committed: list[Path] = []
        if self.active_mode == "git_worktree" and self._worktree_dir and self._worktree_dir.exists():
            skip = {".git", ".venv", "__pycache__", ".vortex_verify", ".vortex_memory", "node_modules"}
            for root, dirs, files in os.walk(self._worktree_dir):
                dirs[:] = [d for d in dirs if d not in skip]
                for fn in files:
                    src = Path(root) / fn
                    try:
                        rel = str(src.relative_to(self._worktree_dir))
                        mtime_ns = src.stat().st_mtime_ns
                    except Exception:
                        continue
                    prev_mtime = self._baseline_mtimes.get(rel)
                    dst = (self.workspace / rel).resolve()
                    should_copy = prev_mtime is None or prev_mtime != mtime_ns
                    if not should_copy and dst.exists():
                        try:
                            should_copy = src.read_bytes() != dst.read_bytes()
                        except Exception:
                            should_copy = True
                    if should_copy:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
                        committed.append(dst)
            self._cleanup_worktree()
        elif self.active_mode == "snapshot":
            for key in list(self._snapshot.original_files) + list(self._snapshot.created_files):
                p = Path(key)
                if p.exists():
                    committed.append(p)
            self._snapshot.original_files.clear()
            self._snapshot.created_files.clear()
        return committed

    def rollback(self) -> list[str]:
        """Revert all tracked edits or discard temporary git worktree."""
        reverted: list[str] = []
        if self.active_mode == "git_worktree":
            self._cleanup_worktree()
            reverted.append(f"discarded worktree ({self.checkpoint_id})")
            return reverted

        if self.active_mode == "snapshot":
            for key, raw_bytes in self._snapshot.original_files.items():
                p = Path(key)
                try:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(raw_bytes)
                    reverted.append(str(p))
                except Exception:
                    pass
            for key in self._snapshot.created_files:
                p = Path(key)
                try:
                    if p.exists() and p.is_file():
                        p.unlink()
                        reverted.append(f"removed:{p}")
                except Exception:
                    pass
            self._snapshot.original_files.clear()
            self._snapshot.created_files.clear()
        return reverted

    def _cleanup_worktree(self) -> None:
        if self._worktree_dir is None:
            return
        wt_dir = self._worktree_dir
        wt_parent = wt_dir.parent
        try:
            subprocess.run(
                ["git", "-C", str(self.workspace), "worktree", "remove", "--force", str(wt_dir)],
                capture_output=True,
                text=True,
                timeout=10,
                encoding="utf-8",
                errors="replace",
            )
        except Exception:
            pass
        shutil.rmtree(wt_parent, ignore_errors=True)
        try:
            subprocess.run(
                ["git", "-C", str(self.workspace), "worktree", "prune"],
                capture_output=True,
                text=True,
                timeout=5,
                encoding="utf-8",
                errors="replace",
            )
        except Exception:
            pass
        self._worktree_dir = None

    def cleanup(self) -> None:
        if self.active_mode == "git_worktree" and self._worktree_dir is not None:
            self._cleanup_worktree()
