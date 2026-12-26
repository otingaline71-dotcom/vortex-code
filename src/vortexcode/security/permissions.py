"""Permission profiles for the VortexCode agent.

Profiles (persisted in ``.vortex_memory/permissions.json``):

* ``normal``   — default. Read/write files, create documents, run Linux commands,
                 run user programs, use the network. Only genuinely destructive
                 actions (rm outside trash, sudo/system packages, chmod, disk
                 format, permission changes) require a one-time ``/confirm``.
* ``strict``   — like normal, but also asks confirmation for package installs.
* ``readonly`` — forbids mutating tools and shell writes; analysis only.

This module augments the existing :class:`SafetyDecision` produced by
``security/guardrails.assess_command`` — it never weakens the hard safety blocks
in guardrails (root wipes, disk format, system paths stay blocked).
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from vortexcode import REPO_ROOT

PROFILES = ("normal", "strict", "readonly")
DEFAULT_PROFILE = "normal"
PROFILE_FILE = REPO_ROOT / ".vortex_memory" / "permissions.json"

_MUTATING_TOOLS = {
    "write_file", "create_file", "save_file", "create", "edit", "insert",
    "str_replace", "str_replace_editor", "make_docx", "write_docx", "make_xlsx",
    "write_xlsx", "make_pptx", "write_pptx", "make_csv", "write_csv", "make_pdf",
    "pdf_merge", "pdf_split", "pdf_extract", "pdf_keep", "pdf_remove",
    "pdf_rotate", "pdf_annotate", "pdf_to_docx", "docx_to_pdf", "office_convert",
    "inherit_apply", "inherit_subclass", "inherit_repair",
    "mouse_move", "mouse_click", "click", "mouse_double_click",
    "mouse_right_click", "mouse_drag", "mouse_scroll",
    "type_text", "write_text", "key_press", "press_key", "hotkey", "key_combo",
    "set_wallpaper", "wallpaper_set", "wallpaper_restore", "restore_wallpaper",
}

_INSTALL_RE = re.compile(
    r"\b(pip3?\s+install|python[0-9.]*\s+-m\s+pip\s+install|npm\s+(i|install)|"
    r"dnf\s+install|apt(-get)?\s+install|yum\s+install|pacman\s+-S|snap\s+install)\b",
    re.IGNORECASE,
)

_SHELL_WRITE_RE = re.compile(
    r"(^|[;&|]\s*)(>|>>|tee\b|rm\b|mv\b|cp\b|mkdir\b|touch\b|truncate\b|chmod\b|chown\b|ln\b)",
    re.IGNORECASE,
)


def get_profile() -> str:
    try:
        raw = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
        profile = str(raw.get("profile") or DEFAULT_PROFILE).strip().lower()
        return profile if profile in PROFILES else DEFAULT_PROFILE
    except Exception:
        return DEFAULT_PROFILE


def set_profile(profile: str) -> str:
    name = (profile or "").strip().lower()
    if name not in PROFILES:
        raise ValueError(f"Неизвестный профиль `{profile}`. Доступно: {', '.join(PROFILES)}")
    PROFILE_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"profile": name, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    PROFILE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return name


def describe(profile: str | None = None) -> dict[str, list[str]]:
    name = profile or get_profile()
    if name == "readonly":
        return {
            "allowed": ["read_document", "open", "pdf_info", "pdf_text", "search_dir",
                        "find_file", "web_search", "web_read", "sandbox_test", "verify_output"],
            "confirm": [],
            "blocked": ["write_file", "edit", "make_docx", "make_xlsx", "make_pptx",
                        "make_pdf", "office_convert", "shell-запись (rm/mv/cp/mkdir >)"],
        }
    confirm = ["rm вне корзины", "sudo / системные пакеты", "chmod / права",
               "форматирование/разметка диска", "изменение системных настроек"]
    if name == "strict":
        confirm.append("pip/npm/dnf install (установка зависимостей)")
    return {
        "allowed": ["чтение и создание файлов", "редактирование и перемещение файлов",
                    "Word/Excel/PowerPoint/PDF/CSV", "терминал Linux", "запуск программ",
                    "открытие приложений", "буфер обмена", "Python-скрипты",
                    "venv + pip (normal)", "сеть и разрешённые API",
                    "Рабочий стол/Документы/Загрузки"],
        "confirm": confirm,
        "blocked": ["wipe root/home, disk format, shutdown/reboot, системные пути"],
    }


def _first_token(action: str) -> str:
    stripped = (action or "").strip()
    if not stripped:
        return ""
    head = re.split(r"\s+", stripped.splitlines()[0])[0]
    return head.strip("\"'<>").lower()


def apply_profile(action: str, decision: Any) -> Any:
    """Mutate/patch a :class:`SafetyDecision` according to the active profile."""
    profile = get_profile()
    first = _first_token(action)
    raw = (action or "").strip()

    if profile == "readonly":
        if first in _MUTATING_TOOLS:
            decision.blocked = True
            decision.risk = "readonly"
            decision.summary = f"профиль READONLY: инструмент `{first}` запрещён"
            return decision
        if first not in ("read_document", "open", "pdf_info", "pdf_text", "search_dir",
                         "search_file", "find_file", "filemap", "web_search", "web_read",
                         "sandbox_test", "verify_output", "sfr", "list_attachments",
                         "goto", "scroll_down", "scroll_up", "submit", "lean_check",
                         "vuln_scan", "flag_scan", "binary_inspect", "hex_view") and (
            _SHELL_WRITE_RE.search(raw) or first not in _COMMON_READ_CMDS
        ):
            decision.blocked = True
            decision.risk = "readonly"
            decision.summary = "профиль READONLY: запись/изменение запрещены"
        return decision

    if profile == "strict" and _INSTALL_RE.search(raw):
        decision.requires_confirmation = True
        decision.risk = "install"
        decision.targets = ["/venv" if "pip" in raw.lower() else "system"]
        decision.summary = "установка зависимостей (strict-профиль) требует подтверждения"
        if not getattr(decision, "token", ""):
            from vortexcode.security.guardrails import _token as _make_token

            decision.token = _make_token(raw, "install")
        return decision

    return decision


_COMMON_READ_CMDS = {
    "ls", "cat", "head", "tail", "grep", "rg", "find", "pwd", "echo", "wc", "sed",
    "awk", "python", "python3", "file", "stat", "du", "df", "which", "tree",
    "git", "sort", "uniq", "cut", "jq", "curl", "wget", "env", "printenv",
}
