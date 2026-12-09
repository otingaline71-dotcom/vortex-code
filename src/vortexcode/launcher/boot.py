"""Staged 20–30 s boot animation + fastfetch card for the VortexCode harness.

The animation is intentionally slow on a real interactive TTY and collapses to a
no-op outside of it. This keeps CI, pipes and repeated in-session boots fast while
preserving the requested 22–28 s startup show on a terminal.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn

from vortexcode import CONFIG_DIR

from .sysinfo import (
    SystemInfo,
    collect_sysinfo,
    harness_policy,
    render_fastfetch,
    render_os_picker,
)

_BOOT_STATE: dict[str, bool] = {"done": False}
_TRUTHY = {"1", "true", "yes", "on", "y"}


def reset_boot_state() -> None:
    """Forget that a full boot already happened (used by tests and ``boot``)."""

    _BOOT_STATE["done"] = False


def boot_completed() -> bool:
    """Return True when the full boot/card already ran in this process."""

    return _BOOT_STATE["done"]


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def _interactive() -> bool:
    try:
        return bool(sys.stdout.isatty() and sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _target_label(colab_url: str | None) -> str:
    raw = (colab_url or "").strip()
    if not raw or raw.lower() in ("auto", "free", "pool"):
        return "Free LLM API Pool (Auto-Failover)"
    return f"Google Colab ({raw})"


def _workspace_bits(workspace: Path) -> list[str]:
    parts = []
    for name in ("src", "config", "tools", "plugins", ".vortex_memory"):
        parts.append(f"{name}={'OK' if (workspace / name).exists() else 'MISS'}")
    configs = list((CONFIG_DIR).glob("*.yaml"))
    parts.append(f"config_yaml={len(configs)}")
    return parts


def _build_phases(
    info: SystemInfo,
    workspace: Path,
    port: int,
) -> list[tuple[str, float, list[str]]]:
    return [
        (
            "🧭 ENV",
            5.0,
            [
                f"Рабочая директория: {workspace}",
                "Проверка структуры проекта: src/, config/, tools/, plugins/",
                "Окружение: " + " ".join(_workspace_bits(workspace)),
                "Память ИИ: .vortex_memory/ и файловый контекст",
                f"Client Port: http://127.0.0.1:{port}",
            ],
        ),
        (
            "💻 SYSTEM",
            6.0,
            [
                f"ОС: {info.os_label}"
                + ("" if info.os_known else " (требует подтверждения)"),
                f"Оболочка: {info.shell} | Терминал: {info.terminal}",
                f"Python: {info.python}",
                f"Git: {info.git}",
                f"Node: {info.node}",
            ],
        ),
        (
            "⚙ RESOURCES",
            6.0,
            [
                f"CPU: {info.cpu} ({info.cores} cores)",
                f"Память: {info.memory} | GPU: {info.gpu}",
                f"Документы: {info.docs}",
                f"Формальная проверка: {info.lean}",
            ],
        ),
        (
            "🛡 SECURITY",
            4.0,
            [
                f"Guardrails: {info.security} (sandbox={info.sandbox})",
                f"Секреты: {info.secrets} — .env/.vortex_memory/trajectories не выводятся",
                "Опасные действия: подтверждение вне рабочей директории",
                f"Оптимизация контекста: {info.opt}",
            ],
        ),
        (
            "⚡ READY",
            3.0,
            [
                f"Цель LLM: {info.target}",
                "Сборка TUI-карточки системы",
                f"Режим: {info.mode} | security={info.security} | optimization={info.opt}",
            ],
        ),
    ]


def _resolve_total(policy: dict[str, Any]) -> float:
    boot = policy.get("boot") if isinstance(policy.get("boot"), dict) else {}
    try:
        minimum = float(boot.get("min_seconds", 20))
    except (TypeError, ValueError):
        minimum = 20.0
    try:
        maximum = float(boot.get("max_seconds", 30))
    except (TypeError, ValueError):
        maximum = 30.0
    if maximum < minimum:
        minimum, maximum = maximum, minimum
    try:
        target = float(boot.get("target_seconds", 24))
    except (TypeError, ValueError):
        target = (minimum + maximum) / 2

    override = os.environ.get("VORTEX_BOOT_SECONDS", "").strip()
    if override:
        try:
            return max(0.0, float(override))
        except ValueError:
            pass
    return max(minimum, min(maximum, target))


def _sleep_progress(progress: Progress, task_id: Any, seconds: float) -> None:
    if seconds <= 0:
        return
    ticks = max(1, min(20, int(seconds / 0.12)))
    slice_seconds = seconds / ticks
    for _ in range(ticks):
        time.sleep(slice_seconds)
        progress.advance(task_id, advance=seconds / ticks)


def _maybe_confirm_os(info: SystemInfo, console: Console) -> SystemInfo:
    if info.os_known or not _interactive():
        return info
    console.print("[yellow]OS: unknown (awaiting confirmation)[/yellow]")
    try:
        answer = input("Какая у вас операционная система? (Windows/Linux/macOS): ").strip()
    except (EOFError, KeyboardInterrupt):
        return info
    if not answer:
        return info
    info.os_label = f"{answer} (user-confirmed)"
    info.os_known = True
    return info


def _resolve_pick_os(pick_os: bool | None, os_override: str | None) -> bool:
    if pick_os is not None:
        return pick_os
    if os_override:
        return False
    if _env_truthy("VORTEX_OS_AUTO"):
        return False
    if _env_truthy("VORTEX_OS_PICK"):
        return _interactive()
    return _interactive() and not _BOOT_STATE["done"]


def run_harness_boot(
    port: int = 8765,
    colab_url: str | None = None,
    mode: str | None = None,
    workspace: Path | None = None,
    quick: bool | None = None,
    force: bool = False,
    show_card: bool | None = None,
    os_override: str | None = None,
    pick_os: bool | None = None,
    summary: bool = True,
    console: Console | None = None,
) -> SystemInfo:
    """Run the boot sequence and return the collected :class:`SystemInfo`.

    ``quick`` / ``force``:
    - ``force=True`` always plays the full animation.
    - ``quick=True`` skips sleeping but still probes.
    - ``quick=None`` auto-selects quick mode for non-TTY, disabled boot, or a
      repeated in-session boot.
    """

    target_console = console or Console(legacy_windows=False)
    policy = harness_policy()
    boot_policy = policy.get("boot") if isinstance(policy.get("boot"), dict) else {}
    disabled = _env_truthy(str(boot_policy.get("disable_env", "VORTEX_BOOT_DISABLE")))

    if quick is None:
        quick = (
            not force
            and (_BOOT_STATE["done"] or disabled or not _interactive() or _env_truthy(
                str(boot_policy.get("quick_env", "VORTEX_BOOT_QUICK"))
            ))
        )
    if disabled and not force:
        quick = True
    if show_card is None:
        show_card = not quick

    ws = Path(workspace or Path.cwd()).expanduser()
    os_override = (os_override or os.environ.get("VORTEX_OS", "")).strip() or None
    if _resolve_pick_os(pick_os, os_override):
        picked = render_os_picker(target_console)
        if picked:
            os_override = picked
    info = collect_sysinfo(
        workspace=ws,
        mode=mode,
        target=_target_label(colab_url),
        os_override=os_override,
    )

    if not quick:
        total = _resolve_total(policy)
        phases = _build_phases(info, ws, port)
        base = sum(seconds for _, seconds, _ in phases) or 1.0
        scale = total / base
        target_console.print(
            f"[bold bright_magenta]◆[/] [bold bright_yellow]VORTEXCODE[/] "
            f"[bold bright_cyan]TUI BOOT[/] [dim]· {total:.0f}s · "
            f"sec={str(policy.get('security', 'strict')).upper()} · "
            f"opt={str(policy.get('optimization', 'lean')).upper()}[/dim]"
        )
        with Progress(
            SpinnerColumn(style="bright_cyan"),
            TextColumn("[bold bright_green]⚡[/bold bright_green]"),
            BarColumn(bar_width=28, style="magenta", complete_style="bright_green"),
            TextColumn("[bold bright_yellow]{task.percentage:>3.0f}%[/bold bright_yellow]"),
            TextColumn("[bold cyan]{task.description}[/bold cyan]"),
            console=target_console,
            transient=True,
        ) as progress:
            task_id = progress.add_task("Инициализация…", total=total)
            for title, seconds, messages in phases:
                phase_seconds = seconds * scale
                per_message = phase_seconds / max(1, len(messages))
                for message in messages:
                    progress.update(
                        task_id,
                        description=f"[{title}] {message}",
                    )
                    _sleep_progress(progress, task_id, per_message)
        info = _maybe_confirm_os(info, target_console)

    if show_card and boot_policy.get("fastfetch", True):
        render_fastfetch(info, console=target_console)

    if summary:
        target_console.print("[bold bright_green]✅ Готово[/bold bright_green]")
    _BOOT_STATE["done"] = True
    return info


def run_sysinfo(
    port: int = 8765,
    colab_url: str | None = None,
    mode: str | None = None,
    workspace: Path | None = None,
    os_override: str | None = None,
    pick_os: bool | None = None,
    console: Console | None = None,
) -> SystemInfo:
    """Probe and render the card without any animation."""

    target_console = console or Console(legacy_windows=False)
    os_override = (os_override or os.environ.get("VORTEX_OS", "")).strip() or None
    if _resolve_pick_os(pick_os, os_override):
        picked = render_os_picker(target_console)
        if picked:
            os_override = picked
    info = collect_sysinfo(
        workspace=workspace or Path.cwd(),
        mode=mode,
        target=_target_label(colab_url),
        os_override=os_override,
    )
    render_fastfetch(info, console=target_console, full=True)
    target_console.print("[bold bright_green]✅ Готово[/bold bright_green]")
    return info
