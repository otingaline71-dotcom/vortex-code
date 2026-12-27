"""Security guardrails: destructive-action assessment and safe backups."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
import re
import shlex
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from vortexcode import CONFIG_DIR

_GUARD_STATE = threading.local()


@contextmanager
def temporary_guard_bypass(reason: str = "agent-run") -> Iterator[None]:
    """Temporarily disable non-critical guardrails while an agent task is running.

    Severe shell hard-blocks (root/home wipe, disk format, shutdown) stay active.
    On context exit (including exceptions) the normal protection is restored.
    """
    depth = int(getattr(_GUARD_STATE, "depth", 0))
    _GUARD_STATE.depth = depth + 1
    _GUARD_STATE.reason = reason
    try:
        yield
    finally:
        _GUARD_STATE.depth = depth
        if depth == 0:
            _GUARD_STATE.reason = ""


def guard_bypass_active() -> bool:
    return int(getattr(_GUARD_STATE, "depth", 0)) > 0


def security_guard_enabled() -> bool:
    """Global switch for heuristic command guardrails.

    Disabled by default at user request; set VORTEX_ENABLE_SECURITY_GUARD=1
    to opt back into the path/confirmation checks.
    """
    raw = (os.environ.get("VORTEX_ENABLE_SECURITY_GUARD") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}

_WRITE_LIKE_PREFIXES = (
    "write_file ",
    "create_file ",
    "save_file ",
    "create ",
    "edit ",
    "insert ",
    "str_replace_editor ",
    "make_docx ",
    "write_docx ",
)

_STRUCTURED_COMMANDS = {
    "open",
    "goto",
    "scroll_up",
    "scroll_down",
    "find_file",
    "filemap",
    "sandbox_test",
    "test_file",
    "run_tests",
    "harness_verify",
    "harness_rollback",
    "harness_trace",
    "verify_output",
    "read_document",
    "doc_read",
    "extract_document",
    "make_docx",
    "write_docx",
    "lean_check",
    "lean_verify",
    "attach_file",
    "list_attachments",
    "view_image",
    "submit",
    "forfeit",
    "delegate",
    "orchestrate",
    "vuln_scan",
    "flag_scan",
    "binary_inspect",
    "hex_view",
    "crypto_codec",
    "http_probe",
    "port_scan",
    "session_open",
    "session_send",
    "session_read",
    "session_close",
    "computer_status",
    "computer_capabilities",
    "screenshot",
    "screen_shot",
    "screen_size",
    "mouse_position",
    "mouse_move",
    "mouse_click",
    "click",
    "mouse_double_click",
    "mouse_right_click",
    "mouse_drag",
    "mouse_scroll",
    "type_text",
    "write_text",
    "key_press",
    "press_key",
    "hotkey",
    "key_combo",
    "set_wallpaper",
    "wallpaper_set",
    "wallpaper_status",
    "wallpaper_restore",
    "restore_wallpaper",
    "computer_backups",
    "backups_list",
    "computer_cleanup",
    "cleanup_backups",
    "make_3d_game",
    "create_3d_game",
    "list_3d_games",
    "run_3d_game",
    "open_3d_editor",
    "delete_3d_game",
    "docker_gate",
    "container_gate",
    "docker_test",
}

_ALWAYS_BLOCK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "system path overwrite",
        re.compile(
            r"(?:>|>>)\s*(?:/(?:etc|usr|bin|sbin|boot|proc|sys|var|lib|lib64)/"
            r"|/dev/(?!null(?:\s|$|[;&|])|stdout(?:\s|$|[;&|])|stderr(?:\s|$|[;&|])|fd/))",
            re.IGNORECASE,
        ),
    ),
    (
        "windows system overwrite",
        re.compile(r"(?:>|>>)\s*[a-z]:[\\/]windows[\\/]", re.IGNORECASE),
    ),
    (
        "loopback control-plane escalation",
        re.compile(
            r"(?:curl|wget|fetch|http|python[0-9.]*\s+-c|powershell|invoke-webrequest)"
            r"[^\n]*(?:127\.0\.0\.1|localhost):8765/api/(?:plugins|colab/register|agent|harness)",
            re.IGNORECASE,
        ),
    ),
]

_SHELL_BLOCK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "raw disk format/overwrite",
        re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|wipefs|dd\s+if=.*?\s+of=/dev/)\b", re.IGNORECASE),
    ),
    (
        "host shutdown/reboot",
        re.compile(r"(?:^|[;&|\s])(?:shutdown|reboot|poweroff|halt)(?:\s|$)", re.IGNORECASE),
    ),
    (
        "root/home filesystem wipe",
        re.compile(
            r"(?:^|[;&|\s])rm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r)\s+"
            r"(?:/|/\*|~|\$HOME)(?:\s|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "windows drive wipe",
        re.compile(r"\b(?:del|erase|rd|rmdir)\s+/[sq]\s+[a-z]:\\(?:\s|$|\*)", re.IGNORECASE),
    ),
    (
        "windows format",
        re.compile(r"\bformat\s+[a-z]:", re.IGNORECASE),
    ),
    (
        "fork bomb",
        re.compile(r":\(\)\s*\{\s*:\|\:&\s*\}\s*;:"),
    ),
]

_ASSESS_FIRST = {
    "rm", "del", "erase", "rd", "rmdir", "chmod", "chown", "chgrp",
    "setfacl", "takeown", "icacls", "iptables", "ip6tables", "nft", "ufw",
    "firewall-cmd", "netsh", "systemctl", "service", "launchctl", "sc", "reg",
    "bcdedit", "git", "find", "xargs", "shutdown", "reboot", "poweroff", "halt",
    "mkfs", "dd", "wipefs", "format", "shred", "bash", "sh", "zsh", "fish",
    "powershell", "pwsh", "cmd", "sudo", "env", "timeout", "nohup", "command",
}

_DESTRUCTIVE_PATTERNS: list[tuple[str, re.Pattern[str], bool]] = [
    (
        "массовое удаление",
        re.compile(
            r"(?:^|[;&|\s])(?:rm\s+(?:-[a-z]*[rf][a-z]*\s*)+|"
            r"del\s+/[sq]\s+|erase\s+/[sq]\s+|rd\s+/s\s+|rmdir\s+/s\s+|"
            r"rmtree\s+)",
            re.IGNORECASE,
        ),
        True,
    ),
    (
        "рекурсивная смена прав",
        re.compile(
            r"\b(?:chmod\s+-R|chown\s+-R|chgrp\s+-R|setfacl\s+-R|"
            r"icacls\s+.*?/grant|takeown\s+/f)\b",
            re.IGNORECASE,
        ),
        True,
    ),
    (
        "изменение сетевых правил/файрвола",
        re.compile(r"\b(?:iptables|ip6tables|nft|ufw|firewall-cmd|netsh\s+advfirewall)\b", re.IGNORECASE),
        False,
    ),
    (
        "управление системными службами",
        re.compile(
            r"\b(?:systemctl\s+(?:stop|disable|mask|restart|kill)|"
            r"service\s+\S+\s+(?:stop|restart)|launchctl\s+(?:unload|remove)|"
            r"sc\s+(?:stop|delete)|reg\s+delete|bcdedit)\b",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        "разрушительные git-операции",
        re.compile(
            r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-z]*f|checkout\s+--\s+\.|"
            r"push\s+--force|push\s+-f)\b",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        "удаление БД/таблиц",
        re.compile(r"\b(?:drop\s+(?:database|table|schema)|truncate\s+table)\b", re.IGNORECASE),
        False,
    ),
    (
        "удаление через find/xargs",
        re.compile(r"\bfind\b[^\n]*\s-delete\b|\bxargs\s+rm\b", re.IGNORECASE),
        True,
    ),
    (
        "удаление по маске",
        re.compile(r"\b(?:rm|del|erase)\b[^\n]*\*", re.IGNORECASE),
        True,
    ),
]

_SAFE_CLEANUP_NAMES = {
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".tox",
    ".cache",
    ".coverage",
    "htmlcov",
    "build",
    "dist",
    "node_modules",
}

_PROTECTED_PREFIXES = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/boot",
    "/dev",
    "/proc",
    "/sys",
    "/var",
    "/lib",
    "/lib64",
    "/opt",
    "/root",
)
_PROTECTED_HOME = (".ssh", ".gnupg", ".config", ".local/share/keyrings")
_WINDOWS_PROTECTED = (
    "c:\\windows",
    "c:\\program files",
    "c:\\programdata",
)


@dataclass
class SafetyDecision:
    blocked: bool = False
    requires_confirmation: bool = False
    risk: str = ""
    targets: list[str] = field(default_factory=list)
    summary: str = ""
    token: str = ""
    command: str = ""

    @property
    def allowed(self) -> bool:
        return not self.blocked and not self.requires_confirmation


def security_policy() -> dict[str, Any]:
    """Load strict security policy from config/harness.yaml (safe defaults)."""

    defaults: dict[str, Any] = {
        "mode": "strict",
        "require_confirmation_for_destructive": True,
        "backup_before_overwrite": True,
        "redact_secrets": True,
        "untrusted_data_wrapping": True,
    }
    path = CONFIG_DIR / "harness.yaml"
    if not path.is_file():
        return defaults
    try:
        import yaml
    except ImportError:
        return defaults
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return defaults
    section = raw.get("harness", raw)
    policy = section.get("security_policy") if isinstance(section, dict) else None
    if isinstance(policy, dict):
        defaults.update(policy)
    return defaults


def _first_token(command: str) -> str:
    stripped = (command or "").strip()
    if not stripped:
        return ""
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        tokens = stripped.split()
    return tokens[0].lower() if tokens else ""


def _is_structured_action(command: str) -> bool:
    stripped = (command or "").strip()
    if not stripped:
        return True
    first = _first_token(stripped)
    if first in _STRUCTURED_COMMANDS:
        return True
    if stripped.lower().startswith(_WRITE_LIKE_PREFIXES):
        return True
    return bool(
        first.startswith(
            (
                "harness_",
                "inherit_",
                "mem_",
                "router_",
                "web_",
                "gh_",
                "session_",
                "plugin",
            )
        )
    )


def _is_protected_path(path: Path) -> bool:
    text = str(path)
    low = text.lower()
    if low.startswith(_WINDOWS_PROTECTED) or low == "c:\\":
        return True
    for prefix in _PROTECTED_PREFIXES:
        if text == prefix or text.startswith(prefix + os.sep):
            return True
    home = Path.home()
    for hidden in _PROTECTED_HOME:
        protected = home / hidden
        if path == protected or protected in path.parents:
            return True
    return False


def _within(path: Path, workspace: Path) -> bool:
    try:
        resolved = path.resolve()
        ws = workspace.resolve()
    except OSError:
        return False
    return resolved == ws or ws in resolved.parents


def _resolve_target(raw: str, workspace: Path) -> Path:
    clean = raw.strip().strip("\"'")
    clean = clean.rstrip("/\\")
    if clean in ("", ".", "./", "*", "./*", ".\\*"):
        return workspace
    if clean in ("~", "$HOME", "${HOME}"):
        return Path.home()
    path = Path(clean).expanduser()
    if not path.is_absolute():
        path = workspace / path
    return path


def _extract_paths(command: str, workspace: Path) -> list[Path]:
    """Best-effort extraction of filesystem targets from destructive commands."""

    paths: list[Path] = []
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()

    commands = {"rm", "del", "erase", "rd", "rmdir", "chmod", "chown", "chgrp", "takeown"}
    index = 0
    while index < len(tokens):
        token = tokens[index].lower()
        if token in commands:
            cursor = index + 1
            while cursor < len(tokens) and tokens[cursor].startswith("-"):
                cursor += 1
            if token in ("chmod", "chown", "chgrp") and cursor < len(tokens):
                cursor += 1  # mode / owner
            while cursor < len(tokens):
                candidate = tokens[cursor]
                if candidate in (";", "&&", "||", "|", "&", ">", ">>"):
                    break
                if not candidate.startswith("-"):
                    paths.append(_resolve_target(candidate, workspace))
                cursor += 1
        index += 1

    for match in re.finditer(r"(?:>|>>)\s*([^\s;&|]+)", command):
        paths.append(_resolve_target(match.group(1), workspace))

    unique: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _is_safe_cleanup(path: Path, workspace: Path) -> bool:
    if not _within(path, workspace):
        return False
    if path.resolve() == workspace.resolve():
        return False
    return any(part in _SAFE_CLEANUP_NAMES for part in path.parts)


def _token(command: str, risk: str) -> str:
    normalized = " ".join((command or "").split())
    return hashlib.sha256(f"{risk}|{normalized}".encode()).hexdigest()[:12]


def assess_command(command: str, workspace: Path | str) -> SafetyDecision:
    """Assess a shell/AI action before execution.

    - hard-blocked actions never run;
    - destructive actions inside the workspace require a one-time confirmation;
    - safe cache/build cleanup is allowed without extra noise.
    """

    raw = (command or "").strip()
    decision = SafetyDecision(command=raw)
    if not raw or _is_structured_action(raw):
        return decision

    if guard_bypass_active():
        # While the agent executes a task, do not block commands on heuristic
        # path/confirmation checks (which caused false positives). Keep severe
        # destructive shell hard-blocks and real device writes. Exit of the
        # context restores the full guard immediately.
        for label, pattern in _SHELL_BLOCK_PATTERNS:
            if pattern.search(raw):
                decision.blocked = True
                decision.risk = label
                decision.summary = f"действие заблокировано ({label}); цель вне допустимой зоны"
                decision.targets = [t for t in re.findall(r"(?:^|\s)(/[^\s;&|]*)", raw)][:5]
                return decision
        if re.search(
            r"(?:>|>>)\s*/dev/(?!null(?:\s|$|[;&|])|stdout(?:\s|$|[;&|])|stderr(?:\s|$|[;&|])|fd/)",
            raw,
            re.IGNORECASE,
        ):
            decision.blocked = True
            decision.risk = "device overwrite"
            decision.summary = "действие заблокировано (device overwrite); цель вне допустимой зоны"
            return decision
        return decision

    for label, pattern in _ALWAYS_BLOCK_PATTERNS:
        if pattern.search(raw):
            decision.blocked = True
            decision.risk = label
            decision.summary = f"действие заблокировано ({label}); цель вне допустимой зоны"
            decision.targets = [t for t in re.findall(r"(?:^|\s)(/[^\s;&|]*)", raw)][:5]
            return decision

    first = _first_token(raw)
    if first not in _ASSESS_FIRST and not first.startswith(("mkfs", "wipefs")):
        return decision

    for label, pattern in _SHELL_BLOCK_PATTERNS:
        if pattern.search(raw):
            decision.blocked = True
            decision.risk = label
            decision.summary = f"действие заблокировано ({label}); цель вне допустимой зоны"
            decision.targets = [t for t in re.findall(r"(?:^|\s)(/[^\s;&|]*)", raw)][:5]
            return decision

    policy = security_policy()
    require_confirmation = bool(policy.get("require_confirmation_for_destructive", True))

    for label, pattern, path_based in _DESTRUCTIVE_PATTERNS:
        if not pattern.search(raw):
            continue
        if not path_based:
            decision.requires_confirmation = require_confirmation
            decision.risk = label
            decision.targets = ["system"]
            decision.summary = f"{label}: системное действие требует подтверждения"
            decision.token = _token(raw, label)
            return decision

        targets = _extract_paths(raw, Path(workspace))
        if not targets:
            targets = [Path(workspace)]
        outside = [path for path in targets if not _within(path, Path(workspace))]
        protected = [path for path in targets if _is_protected_path(path)]
        if outside or protected:
            decision.blocked = True
            decision.risk = label
            decision.targets = [str(path) for path in (outside or protected)][:8]
            decision.summary = (
                f"действие заблокировано ({label}): цель вне рабочей директории "
                "или системный путь"
            )
            return decision
        if targets and all(_is_safe_cleanup(path, Path(workspace)) for path in targets):
            return decision  # safe cache/build cleanup needs no confirmation
        decision.requires_confirmation = require_confirmation
        decision.risk = label
        decision.targets = [str(path) for path in targets][:8]
        decision.summary = f"{label}: {', '.join(decision.targets)}"
        decision.token = _token(raw, label)
        return decision

    return decision


def backup_before_overwrite(path: Path | str) -> Path | None:
    """Create a single ``<file>.bak`` backup before overwriting an existing file."""

    policy = security_policy()
    if not bool(policy.get("backup_before_overwrite", True)):
        return None
    target = Path(path)
    if target.suffix == ".bak" or not target.is_file():
        return None
    backup = target.with_name(target.name + ".bak")
    try:
        shutil.copy2(target, backup)
        return backup
    except OSError:
        return None
