"""Full-screen OS picker TUI (prompt_toolkit) with real fastfetch previews.

This is the interactive "normal OS selection" screen: arrow keys / j k move the
highlight, Enter applies the choice, q/Esc cancels. The right pane renders the
real fastfetch dashboard for the highlighted OS. Non-interactive callers should
use the table fallback in :mod:`vortexcode.launcher.sysinfo`.
"""

from __future__ import annotations

import io
import shutil
from dataclasses import replace
from pathlib import Path

from rich.console import Console

from .sysinfo import OS_CHOICES, collect_sysinfo, render_fastfetch


class TUIPickerUnavailable(RuntimeError):
    """Raised when prompt_toolkit cannot run the full-screen picker."""


def _preview_ansi(info: object, width: int) -> str:
    buffer = io.StringIO()
    console = Console(
        file=buffer,
        force_terminal=True,
        color_system="truecolor",
        width=max(50, width),
        height=40,
    )
    render_fastfetch(info, console=console, simple=True)  # type: ignore[arg-type]
    return buffer.getvalue()


def pick_os_tui(default_key: str | None = None) -> str | None:
    """Run the full-screen picker and return the chosen OS key (or None)."""

    try:
        from prompt_toolkit import Application
        from prompt_toolkit.formatted_text import ANSI, FormattedText
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout, VSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.styles import Style
    except Exception as exc:  # pragma: no cover - dependency/runtime guard
        raise TUIPickerUnavailable(str(exc)) from exc

    try:
        columns = shutil.get_terminal_size(fallback=(120, 40)).columns
    except OSError:
        columns = 120
    preview_width = max(56, columns - 34)

    base = collect_sysinfo(workspace=Path.cwd(), mode="hybrid")
    previews: list[str] = []
    for choice in OS_CHOICES:
        info = replace(
            base,
            os_label=choice.label,
            distro_id=choice.distro_id,
            os_known=True,
        )
        previews.append(_preview_ansi(info, preview_width))

    selected = [0]
    if default_key:
        key = default_key.strip().lower()
        for index, choice in enumerate(OS_CHOICES):
            if choice.key == key:
                selected[0] = index
                break

    def choices_text() -> FormattedText:
        fragments: list[tuple[str, str]] = []
        for index, choice in enumerate(OS_CHOICES):
            if index == selected[0]:
                line = f" ▶ {index + 1:>2}. {choice.label:<24} "
                fragments.append(("class:selected", line))
            else:
                line = f"   {index + 1:>2}. {choice.label:<24} "
                fragments.append(("class:choice", line))
            if index != len(OS_CHOICES) - 1:
                fragments.append(("", "\n"))
        return FormattedText(fragments)

    def preview_text() -> ANSI:
        return ANSI(previews[selected[0]])

    def header_text() -> FormattedText:
        return FormattedText(
            [("class:header", "  ◆ VortexCode  ·  выбор ОС / fastfetch logo  ")]
        )

    def footer_text() -> FormattedText:
        return FormattedText(
            [
                (
                    "class:footer",
                    "  ↑/↓ или j/k — выбор   ·   Enter — подтвердить   ·   q/Esc — отмена  ",
                )
            ]
        )

    bindings = KeyBindings()

    @bindings.add("up")
    @bindings.add("k")
    def _up(event) -> None:  # type: ignore[no-untyped-def]
        selected[0] = (selected[0] - 1) % len(OS_CHOICES)
        event.app.invalidate()

    @bindings.add("down")
    @bindings.add("j")
    def _down(event) -> None:  # type: ignore[no-untyped-def]
        selected[0] = (selected[0] + 1) % len(OS_CHOICES)
        event.app.invalidate()

    @bindings.add("enter")
    def _accept(event) -> None:  # type: ignore[no-untyped-def]
        event.app.exit(result=OS_CHOICES[selected[0]].key)

    @bindings.add("q")
    @bindings.add("escape")
    @bindings.add("c-c")
    def _cancel(event) -> None:  # type: ignore[no-untyped-def]
        event.app.exit(result=None)

    style = Style.from_dict(
        {
            "header": "bg:#005f87 #ffffff bold",
            "footer": "bg:#303030 #d0d0d0",
            "selected": "bg:#00afff #000000 bold",
            "choice": "#d0d0d0",
            "panel": "bg:#1c1c1c #d0d0d0",
            "separator": "#444444",
        }
    )

    body = VSplit(
        [
            Window(
                FormattedTextControl(choices_text),
                width=32,
                style="class:panel",
                wrap_lines=False,
            ),
            Window(width=1, char="│", style="class:separator"),
            Window(
                FormattedTextControl(preview_text),
                style="class:panel",
                wrap_lines=False,
            ),
        ]
    )
    root = HSplit(
        [
            Window(
                FormattedTextControl(header_text),
                height=1,
                style="class:header",
            ),
            body,
            Window(
                FormattedTextControl(footer_text),
                height=1,
                style="class:footer",
            ),
        ]
    )
    application = Application(
        layout=Layout(root),
        key_bindings=bindings,
        full_screen=True,
        style=style,
        mouse_support=False,
    )
    try:
        return application.run()
    except Exception as exc:  # pragma: no cover - terminal/runtime guard
        raise TUIPickerUnavailable(str(exc)) from exc
