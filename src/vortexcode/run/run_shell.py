"""
Interactive OpenCode & EnIGMA Cybersecurity Terminal Shell (TUI) for VortexCode.

Features:
- Cyberpunk Neon ASCII Logo + Animated Boot Sequence
- Persistent AI Memory & File Context Header Bar (`.vortex_memory/CONTEXT.md`)
- Background Client Port Listener Server (`http://127.0.0.1:8765`)
- Automatic File Creation (`write_file`) & Code-to-File extraction
- Instant `Esc` / `Ctrl+C` response stop
"""

from __future__ import annotations

import glob as glob_mod
import json
import os
import platform
import re
import shlex
import sys
import threading

try:
    import termios
except Exception:
    termios = None
import time
import webbrowser
from pathlib import Path
from typing import Any

import uvicorn
from rich import box
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from vortexcode import REPO_ROOT
from vortexcode.agent.agents import DefaultAgent
from vortexcode.agent.conversation import is_conversational_request, is_new_file_request, suggested_filename
from vortexcode.agent.problem_statement import (
    CyberTargetStatement,
    MultimodalAttachmentStatement,
    TextProblemStatement,
)
from vortexcode.bridge.client_port_server import create_app
from vortexcode.bridge.colab_connector import read_windows_clipboard
from vortexcode.environment.vortex_env import get_default_desktop_dir, is_binary_or_image_file
from vortexcode.run.run_single import (
    RichConsoleAgentHook,
    print_expanded_code,
    register_collapsible_code,
    render_collapsed_code_panel,
)

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import run_in_terminal
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
except Exception:
    PromptSession = None  # type: ignore[assignment]
    run_in_terminal = None  # type: ignore[assignment]
    HTML = None  # type: ignore[assignment]
    KeyBindings = None  # type: ignore[assignment]
    Keys = None  # type: ignore[assignment]

try:
    from prompt_toolkit.output.win32 import NoConsoleScreenBufferError
except Exception:
    NoConsoleScreenBufferError = OSError  # type: ignore[assignment,misc]

console = Console(legacy_windows=False)

_PASTED_BUFFER_STORE: dict[int, dict[str, Any]] = {}
_NEXT_PASTE_ID = 1
_LAST_PASTE_EVENT_TS = 0.0
_LAST_PASTE_EVENT_ID = 0
_PASTE_TAG_RE = re.compile(r"\[📋\s*Вставлен код\s*#(\d+)\s*:[^\]]*\]")



def play_boot_animation(
    port: int,
    colab_url: str | None,
    mode: str | None = None,
    workspace: Path | None = None,
) -> None:
    """Render the logo and hand off to the staged harness boot.

    The first interactive boot plays the full 22–28 s animation and fastfetch card;
    repeated in-session boots or non-TTY runs collapse to a quick probe.
    """
    from vortexcode.launcher.boot import boot_completed, run_harness_boot

    if boot_completed():
        return
    run_harness_boot(
        port=port,
        colab_url=colab_url,
        mode=mode,
        workspace=workspace or Path.cwd(),
        console=console,
    )

def start_background_client_port(workspace_dir: Path, host: str = "127.0.0.1", port: int = 8765):
    app = create_app(workspace_dir=workspace_dir, port=port)
    config = uvicorn.Config(app, host=host, port=port, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    time.sleep(0.4)
    return app.state.vortex

def _is_shift_pressed() -> bool:
    """Detect whether Shift is held on Windows so Shift+Enter inserts a newline instead of submitting."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.user32.GetAsyncKeyState(0x10) & 0x8000)
    except Exception:
        return False

def _needs_more_lines(text: str) -> bool:
    """Return True while an open code fence, triple quote, or trailing backslash continuation is active."""
    if not text:
        return False
    if text.count("```") % 2 == 1:
        return True
    if text.count('"""') % 2 == 1 or text.count("'''") % 2 == 1:
        return True
    lines = text.splitlines()
    last_line = lines[-1] if lines else ""
    return last_line == "\\" or last_line.endswith(" \\")

def _has_pending_console_input() -> bool:
    """Return True when more keystrokes are already queued in console input buffer (active paste burst)."""
    if sys.platform != "win32":
        try:
            import select

            if sys.stdin and sys.stdin.isatty():
                rlist, _, _ = select.select([sys.stdin], [], [], 0)
                return bool(rlist)
        except Exception:
            pass
        return False
    try:
        import msvcrt

        if msvcrt.kbhit():
            return True
    except Exception:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        handle = ctypes.windll.kernel32.GetStdHandle(-10)
        if not handle or handle == -1:
            return False
        count = wintypes.DWORD(0)
        if ctypes.windll.kernel32.GetNumberOfConsoleInputEvents(handle, ctypes.byref(count)) and count.value > 0:
            from prompt_toolkit.input import win32 as _pt_win32

            peek_n = min(16, int(count.value))
            arr = (_pt_win32.INPUT_RECORD * peek_n)()
            read_cnt = wintypes.DWORD(0)
            if ctypes.windll.kernel32.PeekConsoleInputW(handle, ctypes.byref(arr), peek_n, ctypes.byref(read_cnt)):
                for i in range(read_cnt.value):
                    if arr[i].EventType == 1 and arr[i].Event.KeyEvent.KeyDown:
                        return True
    except Exception:
        pass
    return False

def _patch_win32_console_reader() -> None:
    """
    Patch prompt_toolkit's Win32 `ConsoleInputReader.read` (capped at 2048 events by default)
    to drain up to 65536 queued events per cycle and coalesce split paste segments.
    """
    if sys.platform != "win32":
        return
    try:
        from prompt_toolkit.input import win32 as _pt_win32
        from prompt_toolkit.key_binding.key_processor import KeyPress
        from prompt_toolkit.keys import Keys
    except Exception:
        return

    cls = getattr(_pt_win32, "ConsoleInputReader", None)
    if cls is None or getattr(cls.read, "_vortex_patched", False):
        return
    orig_read = cls.read

    def _buffered_read(self: Any):
        all_presses: list[Any] = []
        for _ in range(32):
            batch = list(orig_read(self))
            if not batch:
                break
            all_presses.extend(batch)
            try:
                if not _pt_win32.wait_for_handles([self.handle], timeout=0):
                    break
            except Exception:
                break

        if not all_presses:
            return iter(())

        paste_seen = any(kp.key == Keys.BracketedPaste for kp in all_presses)
        if paste_seen or len(all_presses) >= 32:
            merged_parts: list[str] = []
            non_paste_only = True
            out_events: list[Any] = []
            for kp in all_presses:
                if kp.key == Keys.BracketedPaste:
                    non_paste_only = False
                    merged_parts.append(kp.data or "")
                elif not isinstance(kp.key, Keys):
                    merged_parts.append(kp.data or str(kp.key))
                elif kp.key in (Keys.ControlM, Keys.ControlJ):
                    merged_parts.append("\n")
                elif kp.key == Keys.Tab:
                    merged_parts.append("\t")
                else:
                    if merged_parts:
                        joined = "".join(merged_parts)
                        if not non_paste_only or len(joined) >= 32:
                            out_events.append(KeyPress(Keys.BracketedPaste, joined))
                        else:
                            return iter(all_presses)
                        merged_parts.clear()
                    out_events.append(kp)
            if merged_parts:
                joined = "".join(merged_parts)
                if not non_paste_only or "\n" in joined or "\r" in joined or len(joined) >= 32:
                    out_events.append(KeyPress(Keys.BracketedPaste, joined))
                else:
                    return iter(all_presses)
            if out_events:
                return iter(out_events)
        return iter(all_presses)

    _buffered_read._vortex_patched = True  # type: ignore[attr-defined]
    cls.read = _buffered_read

def _store_and_fold_paste(raw_text: str, buf: Any | None, *, show_panel: bool = True) -> bool:
    """
    Store large pasted text (`>= 10` lines or `>= 500` chars) in `_PASTED_BUFFER_STORE`,
    coalesce split Windows conhost paste bursts arriving within 0.9s, print a collapsed
    preview panel, and insert a single-line tag into `buf`.
    """
    global _NEXT_PASTE_ID, _LAST_PASTE_EVENT_TS, _LAST_PASTE_EVENT_ID
    normalized = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return False

    now = time.monotonic()
    lines = normalized.splitlines()
    cur_text = getattr(buf, "text", "") if buf is not None else ""

    if (
        buf is not None
        and _LAST_PASTE_EVENT_ID
        and (now - _LAST_PASTE_EVENT_TS) <= 0.9
        and _LAST_PASTE_EVENT_ID in _PASTED_BUFFER_STORE
    ):
        prev_tag_pat = re.compile(rf"\[📋\s*Вставлен код\s*#{_LAST_PASTE_EVENT_ID}\s*:[^\]]*\]")
        if prev_tag_pat.search(cur_text):
            merged_raw = _PASTED_BUFFER_STORE[_LAST_PASTE_EVENT_ID]["code"].rstrip("\n") + "\n" + normalized.lstrip("\n")
            _PASTED_BUFFER_STORE[_LAST_PASTE_EVENT_ID]["code"] = merged_raw
            m_lines = len(merged_raw.splitlines())
            _PASTED_BUFFER_STORE[_LAST_PASTE_EVENT_ID]["lines"] = m_lines
            _LAST_PASTE_EVENT_TS = now
            new_tag = f"[📋 Вставлен код #{_LAST_PASTE_EVENT_ID}: {m_lines} строк | Alt+E — показать]"
            new_buf_text = prev_tag_pat.sub(lambda _m: new_tag, cur_text, count=1)
            buf.text = new_buf_text
            buf.cursor_position = len(new_buf_text)
            register_collapsible_code(merged_raw, title=f"Вставленный код #{_LAST_PASTE_EVENT_ID}")
            return True

    if len(lines) < 10 and len(normalized) < 500:
        return False

    pid = _NEXT_PASTE_ID
    _NEXT_PASTE_ID += 1
    _LAST_PASTE_EVENT_ID = pid
    _LAST_PASTE_EVENT_TS = now
    _PASTED_BUFFER_STORE[pid] = {
        "code": normalized,
        "lines": len(lines),
        "chars": len(normalized),
        "ts": now,
    }
    register_collapsible_code(normalized, title=f"Вставленный код #{pid}")
    tag = f"[📋 Вставлен код #{pid}: {len(lines)} строк | Alt+E — показать] "
    if buf is not None:
        buf.insert_text(tag)
    if show_panel:
        panel = render_collapsed_code_panel(normalized, title=f"Вставленный код #{pid}")
        if run_in_terminal is not None:
            try:
                run_in_terminal(lambda: console.print(panel))
            except Exception:
                console.print(panel)
        else:
            console.print(panel)
    return True

def _create_prompt_session(runtime: Any = None) -> tuple[Any, Any]:
    """Build a multi-line capable prompt_toolkit session with large-paste folding & Alt+E expansion."""
    if PromptSession is None or KeyBindings is None:
        return None, None
    _patch_win32_console_reader()
    kb = KeyBindings()

    @kb.add("enter")
    def _on_enter(event: Any) -> None:
        buf = event.current_buffer
        if _is_shift_pressed() or _has_pending_console_input() or _needs_more_lines(buf.text):
            buf.insert_text("\n")
        else:
            buf.validate_and_handle()

    @kb.add("escape", "enter")
    @kb.add("c-j")
    def _on_newline(event: Any) -> None:
        event.current_buffer.insert_text("\n")

    @kb.add("c-v")
    @kb.add("s-insert")
    def _on_paste(event: Any) -> None:
        clip = read_windows_clipboard()
        if clip:
            normalized = clip.replace("\r\n", "\n").replace("\r", "\n")
            if not _store_and_fold_paste(normalized, event.current_buffer):
                event.current_buffer.insert_text(normalized)

    if Keys is not None:
        @kb.add(Keys.BracketedPaste)
        def _on_bracketed_paste(event: Any) -> None:
            data = (event.data or "").replace("\r\n", "\n").replace("\r", "\n")
            if data and not _store_and_fold_paste(data, event.current_buffer):
                event.current_buffer.insert_text(data)

    @kb.add("escape", "e")
    @kb.add("f2")
    def _on_expand_Shortcut(event: Any) -> None:
        fallback = getattr(getattr(runtime, "env", None), "open_file", None)
        if run_in_terminal is not None:
            run_in_terminal(lambda: print_expanded_code(console, fallback_path=fallback))
        else:
            print_expanded_code(console, fallback_path=fallback)

    @kb.add("c-c")
    def _on_interrupt(event: Any) -> None:
        event.app.exit(exception=KeyboardInterrupt())

    try:
        return PromptSession(multiline=True, key_bindings=kb, reserve_space_for_menu=0), kb
    except Exception:
        return None, None

_BASE_TTY_ATTRS: list[Any] | None = None

_EN_LAYOUT_CHARS = "`qwertyuiop[]asdfghjkl;'zxcvbnm,.~QWERTYUIOP{}ASDFGHJKL:\"ZXCVBNM<>"
_RU_LAYOUT_CHARS = "ёйцукенгшщзхъфывапролджэячсмитьбюЁЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮ"
_EN_TO_RU_TRANS = str.maketrans(_EN_LAYOUT_CHARS, _RU_LAYOUT_CHARS)

_RU_VOWELS = set("аеёиоуыэюяАЕЁИОУЫЭЮЯ")
_EN_VOWELS = set("aeiouyAEIOUY")
_EN_KEEP_WORDS = {
    "hi", "hey", "hello", "ok", "yes", "no", "exit", "quit", "q", "help",
    "clear", "cls", "reset", "ls", "cd", "pwd", "cat", "rm", "cp", "mv",
    "git", "pip", "uv", "npm", "node", "python", "python3", "bash", "sh",
    "test", "tests", "run", "fix", "bug", "code", "app", "api", "llm",
    "auto", "status", "version", "info", "debug", "env", "whoami",
    "write", "create", "make", "edit", "update", "delete", "check", "show",
    "open", "close", "save", "load", "start", "stop", "install", "snake",
    "game", "script", "file", "files", "model", "models", "chat", "chats",
    "memory", "context", "colab", "mode", "hybrid", "coder", "swe", "cybersec",
    "vortex", "vortexcode", "please", "thanks", "thank", "you", "me", "my",
    "the", "and", "for", "with", "this", "that", "from", "into", "in", "on",
    "to", "of", "is", "it", "do", "does", "not", "no", "why", "how", "what",
}

def _ensure_sane_terminal(exit_altscreen: bool = False) -> None:
    """Restore canonical TTY flags safely without emitting cursor-jumping alt-screen escapes."""
    global _BASE_TTY_ATTRS
    was_corrupted = False
    if termios is not None:
        try:
            if sys.stdin.isatty():
                fd = sys.stdin.fileno()
                attrs = termios.tcgetattr(fd)
                if _BASE_TTY_ATTRS is None:
                    # Capture clean baseline attributes on first healthy check
                    fixed_init = list(attrs)
                    fixed_init[0] |= getattr(termios, "ICRNL", 0)
                    fixed_init[3] |= (
                        termios.ICANON
                        | termios.ECHO
                        | termios.ISIG
                        | getattr(termios, "IEXTEN", 0)
                    )
                    _BASE_TTY_ATTRS = fixed_init
                iflag = attrs[0]
                lflag = attrs[3]
                want_iflag = iflag | getattr(termios, "ICRNL", 0)
                want_lflag = lflag | (
                    termios.ICANON
                    | termios.ECHO
                    | termios.ISIG
                    | getattr(termios, "IEXTEN", 0)
                )
                if iflag != want_iflag or lflag != want_lflag:
                    was_corrupted = True
                    attrs[0] = want_iflag
                    attrs[3] = want_lflag
                    termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except Exception:
            pass
    if was_corrupted and sys.stdout.isatty():
        try:
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()
        except Exception:
            pass

def _fix_ru_layout(text: str) -> str:
    """Convert mistyped English-layout Russian text (e.g. 'ghbdtn' -> 'привет')."""
    s = (text or "").strip()
    if not s or s.startswith(("/", "!", "@", "$", "./", "~/")):
        return text
    if "\n" in s:
        return text
    # Already has Cyrillic characters -> user has Russian layout active
    if re.search(r"[А-Яа-яЁё]", s):
        return text
    # Skip URLs, file paths, filenames with extensions, or code-like expressions
    if re.search(r"(?:https?://|[A-Za-z]:\\|/\w+|\.\w{1,5}\b|[={}()<>\\])", s):
        return text

    words = re.findall(r"[A-Za-z\[\];',.`~]+", s)
    if not words:
        return text
    # Only consider ASCII layout characters present in text
    latin_letters = sum(1 for ch in s if ch.isalpha())
    if latin_letters < 2:
        return text

    all_words_alpha = [w.strip(".,;:'\"`~") for w in words]
    if all(w.lower() in _EN_KEEP_WORDS for w in all_words_alpha if w):
        return text

    en_score = 0
    ru_score = 0
    for w in words:
        w_ru = w.translate(_EN_TO_RU_TRANS)
        w_low = w.lower()
        w_ru_low = w_ru.lower()

        # Strong RU layout signal: layout punctuation inside a word (';', '[', ']', ',')
        if re.search(r"[A-Za-z][;\[\],]|[;\[\]][A-Za-z]", w):
            ru_score += 4

        # Strong EN penalty / RU boost: >=3 letter word with 0 English vowels (e.g. 'ghbdtn', 'rfr', 'dct', 'rjl')
        alpha_part = re.sub(r"[^A-Za-z]", "", w_low)
        if len(alpha_part) >= 3 and not any(c in _EN_VOWELS for c in alpha_part):
            ru_score += 3

        # Common English word check
        if w_low.strip(".,;:'`") in _EN_KEEP_WORDS:
            en_score += 3

        # Russian validity checks on converted word
        if w_ru_low:
            if w_ru_low[0] in ("ъ", "ь", "ы", "й"):
                en_score += 4
            if "ддщ" in w_ru_low or "фьу" in w_ru_low or "шч" in w_ru_low:
                en_score += 3
            ru_vowels = sum(1 for c in w_ru_low if c in _RU_VOWELS)
            if len(w_ru_low) >= 2 and ru_vowels == 0:
                en_score += 4
            elif len(w_ru_low) >= 3 and ru_vowels >= 1:
                # English words often have normal EN vowel ratio and weird RU clusters
                en_vowels = sum(1 for c in alpha_part if c in set("aeiou"))
                if en_vowels == 0:
                    ru_score += 2
                elif len(alpha_part) >= 4 and en_vowels / len(alpha_part) >= 0.35 and ";" not in w and "[" not in w and "]" not in w and "," not in w:
                    en_score += 1

    # Also catch short 2-word / single mistyped RU phrases with rare EN consonant clusters
    en_improbable = len(re.findall(r"(?i)(?:ghb|yfg|pvt|vtq|juh|fvv|cjpl|cgfc|gjv|gj;|rjvf|gthtg|gjxt|crjh|ghjcn|xfcn)", s))
    ru_score += en_improbable * 3

    if ru_score > en_score and ru_score >= 3:
        return text.translate(_EN_TO_RU_TRANS)
    return text

def _read_user_input(pt_session: Any) -> str:
    """Read potentially multi-line user input without cutting off clipboard pastes after line 1."""
    if pt_session is not None and HTML is not None:
        try:
            raw = pt_session.prompt(
                HTML(
                    "<b><ansibrightcyan>vortex</ansibrightcyan> "
                    "<ansibrightmagenta>❯</ansibrightmagenta></b> "
                ),
                prompt_continuation="  ",
                multiline=True,
            )
            return re.sub(r"[ \t]*\\\n", "\n", raw)
        except NoConsoleScreenBufferError:
            pass
    first = console.input(
        "[bold bright_cyan]vortex[/bold bright_cyan] "
        "[bright_magenta]❯[/bright_magenta] "
    )
    lines = [first]
    while _needs_more_lines("\n".join(lines)):
        lines.append(console.input("[dim]  … [/dim] "))
    return re.sub(r"[ \t]*\\\n", "\n", "\n".join(lines))

def _read_explicit_multiline() -> str:
    """Explicit line-by-line input mode started via /multi or /m."""
    console.print(
        "[cyan]📝 Режим многострочного ввода. Введите/вставьте текст и завершите строкой [bold]/end[/bold] (или [bold].end[/bold]):[/cyan]"
    )
    lines: list[str] = []
    while True:
        try:
            line = console.input("[bold bright_cyan]   ║ [/bold bright_cyan]")
        except (KeyboardInterrupt, EOFError):
            console.print("[yellow]Многострочный ввод отменен.[/yellow]")
            return ""
        if line.strip().lower() in ("/end", ".end", "end_of_input"):
            break
        lines.append(line)
    return "\n".join(lines).strip()

def _show_recent_chat_turns(runtime: Any, max_turns: int = 3) -> None:
    """Display the last few turns of the active chat upon entering or switching."""
    mem = runtime.env.memory.get_summary_stats()
    recent = mem.get("recent_turns") or []
    if not recent:
        return
    chunks: list[str] = []
    for idx, t in enumerate(recent[-max_turns:], start=max(1, mem["turns"] - len(recent[-max_turns:]) + 1)):
        ts = f" ({t['time']})" if t.get("time") else ""
        u = str(t.get("user", "")).strip().replace("\n", " ")[:180]
        a = str(t.get("ai") or t.get("assistant_summary") or "").strip().replace("\n", " ")[:180]
        chunks.append(f"[bold cyan]#{idx}{ts} Вы:[/bold cyan] {u}\n[bold green]   ИИ:[/bold green] {a}")
    console.print(
        Panel(
            "\n\n".join(chunks),
            title=f"[bold cyan]📜 История чата #{mem.get('chat_num', 1)}: {mem.get('chat_title', '')}[/bold cyan]",
            border_style="dim cyan",
        )
    )

def _render_chats_table(runtime: Any) -> list[dict[str, Any]]:
    """Render all saved chats in a structured table and return the metadata list."""
    chats = runtime.env.memory.list_chats()
    table = Table(title="💬 Список чатов VortexCode", border_style="bright_cyan", show_lines=True)
    table.add_column("#", style="bold white", justify="right", width=4)
    table.add_column("Активный", justify="center", width=8)
    table.add_column("Название чата", style="bold bright_green")
    table.add_column("Сообщений", justify="right", width=10)
    table.add_column("Файлов", justify="right", width=7)
    table.add_column("Последний запрос", style="dim")

    for ch in chats:
        mark = "[bold bright_yellow]★ ДА[/bold bright_yellow]" if ch["active"] else ""
        preview = str(ch.get("last_preview") or "(пусто)").replace("\n", " ")[:55]
        table.add_row(
            str(ch["num"]),
            mark,
            str(ch["title"]),
            str(ch["turns"]),
            str(ch["files"]),
            preview,
        )
    console.print(table)
    return chats

def _activate_chat_context(runtime: Any, port: int, mode: str, preserve_attachments: bool = False) -> None:
    """Reset ephemeral per-chat buffers and render top status + recent history."""
    if not preserve_attachments:
        runtime.env.attachments.clear()
    runtime.env.open_file = None
    render_top_memory_context_bar(runtime, port, mode)
    _show_recent_chat_turns(runtime)

def _apply_auto_chat_selection(
    runtime: Any,
    port: int,
    mode: str,
    query: str,
    force: bool = False,
) -> dict[str, Any]:
    """Run auto-chat routing before a prompt (preserving attachments) and announce switches."""
    att_names = [r.name for r in runtime.env.attachments.records]
    res = runtime.env.memory.auto_select_chat(query=query, attached_names=att_names, force=force)
    action = res.get("action")
    chat = res.get("chat") or {}
    reason = res.get("reason") or ""
    if action == "switched":
        runtime.env.open_file = None
        console.print(
            f"[bold cyan]🔀 Автоподбор чата:[/bold cyan] "
            f"[bold green]#{chat.get('num')} {chat.get('title')}[/bold green] "
            f"[dim]({reason})[/dim]"
        )
    elif action == "created":
        runtime.env.open_file = None
        console.print(
            f"[bold cyan]✨ Автоподбор чата (новый чат):[/bold cyan] "
            f"[bold green]#{chat.get('num')} {chat.get('title')}[/bold green] "
            f"[dim]({reason})[/dim]"
        )
    return res

def _path_exists_any(cand: str, base_dir: Path | None) -> bool:
    clean = cand.strip().strip("'\"<>")
    if not clean:
        return False
    try:
        p = Path(clean).expanduser()
        if p.exists():
            return True
        if base_dir is not None and not p.is_absolute() and (base_dir / p).exists():
            return True
    except Exception:
        pass
    return False

def _infer_code_extension(code: str) -> str:
    """Infer file extension from pasted code contents."""
    s = (code or "").strip()
    low = s.lower()
    if s.startswith(("{", "[")):
        try:
            import json as _json

            _json.loads(s)
            return ".json"
        except Exception:
            pass
    if "<!doctype html" in low or "<html" in low:
        return ".html"
    if "@echo off" in low:
        return ".bat"
    if "$env:" in low or "write-host" in low:
        return ".ps1"
    if any(tok in s for tok in ("def ", "import ", "ctypes", "if __name__", "print(", "except ")):
        return ".py"
    if any(tok in s for tok in ("function ", "const ", "let ", "console.log", "=>")):
        return ".ts" if ("interface " in s or ": string" in s or ": number" in s) else ".js"
    return ".py"

_DOC_TASK_KEYWORDS = (
    "word", "ворд", "docx", "докс", "длакс", ".doc", "excel", "эксель", "xlsx", ".xls",
    "powerpoint", "pptx", ".ppt", "презентац", "слайд", "pdf", "таблиц", "документ",
    "рассказ", "отчёт", "отчет", "резюме", "письмо", "csv", "report", "presentation",
    "архив", "zip",
    "spreadsheet", "document", "эссе", "докс", "ексел", "эксел", "ппт", "пптикс",
    "без пайтон", "без python", "форд", "ворд",
)
_DOC_TASK_VERBS = (
    "созда", "сдела", "сгенерир", "подготов", "состав", "напиши", "оформи",
    "преобразуй", "конвертир", "create", "make", "generate", "write", "build",
    "export", "convert",
)


def _looks_like_document_task(text: str) -> bool:
    """Heuristic: does the user ask to CREATE/convert a document/data file?"""
    low = (text or "").lower()
    if not low:
        return False
    return any(k in low for k in _DOC_TASK_KEYWORDS) and any(v in low for v in _DOC_TASK_VERBS)


def _looks_like_prose_instruction(line: str) -> bool:
    """Return True when `line` looks like a human task instruction rather than source code."""
    s = line.strip()
    if not s:
        return False
    code_starts = (
        "#", "//", "/*", "*/", "*", '"""', "'''", "@", "def ", "async def ", "class ",
        "import ", "from ", "if ", "elif ", "else:", "for ", "while ", "try:", "except",
        "finally:", "with ", "return", "yield ", "raise ", "pass", "break", "continue",
        "print(", "function ", "const ", "let ", "var ", "export ", "{", "}", "[", "]", "<",
    )
    if s.startswith(code_starts) or line.startswith(("    ", "\t")):
        return False
    if any(op in s for op in ("=", "->", "=>", "::", "();", "():")):
        return False
    if re.search(r"[A-Za-z_][A-Za-z0-9_]*\([^)]*\)", s):
        return False
    has_cyr = bool(re.search(r"[А-Яа-яЁё]{2,}", s))
    if has_cyr:
        return True
    if re.match(r"^(?:fix|refactor|explain|update|rename|save|check|add|remove|debug)\b", s, re.I):
        return True
    return False

def _peel_prose_from_code(raw: str) -> tuple[str, str]:
    """Peel leading and trailing instruction lines from pasted source code -> `(task_text, code_body)`."""
    lines = (raw or "").splitlines()
    if not lines:
        return "", ""
    lead_idx = 0
    while lead_idx < len(lines) and (not lines[lead_idx].strip() or _looks_like_prose_instruction(lines[lead_idx])):
        lead_idx += 1
    trail_idx = len(lines)
    while trail_idx > lead_idx and (not lines[trail_idx - 1].strip() or _looks_like_prose_instruction(lines[trail_idx - 1])):
        trail_idx -= 1

    lead_parts = [ln.strip() for ln in lines[:lead_idx] if ln.strip()]
    trail_parts = [ln.strip() for ln in lines[trail_idx:] if ln.strip()]
    task_text = " ".join(lead_parts + trail_parts).strip()
    code_body = "\n".join(lines[lead_idx:trail_idx]).strip("\n")
    return task_text, code_body

def _is_probable_raw_code(text: str) -> bool:
    """Distinguish raw pasted source code (`>= 4` lines) from ordinary multi-line prose requests."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) < 4 or len(text or "") < 80:
        return False
    kw_hits = 0
    struct_hits = 0
    for ln in lines:
        st = ln.strip()
        if st.startswith(("def ", "async def ", "class ", "import ", "from ", "if __name__", "try:", "except", "finally:", "while ", "for ", "return ", "function ", "const ", "let ", "export ", "#include ")):
            kw_hits += 1
        if ln.startswith(("    ", "\t")) and (st.startswith("#") or "=" in st or "(" in st or ":" in st or ";" in st):
            struct_hits += 1
        elif st.endswith((":", ";", "{", "}")) or re.match(r"^[A-Za-z_][A-Za-z0-9_.]*\s*=\s*[^=]", st):
            struct_hits += 1
    return kw_hits >= 2 or (kw_hits >= 1 and struct_hits >= 2) or struct_hits >= 4

def _determine_target_file_for_code(runtime: Any, task_text: str, code: str) -> Path:
    """Resolve safe destination Path (defaulting to Desktop) without polluting system/harness dirs."""
    ws_dir = Path(runtime.env.workspace_dir).resolve()
    harness_root = getattr(runtime.env, "harness_root", REPO_ROOT).resolve()
    desktop_dir = get_default_desktop_dir()
    base_output_dir = desktop_dir if ws_dir == harness_root else ws_dir

    text = task_text or ""
    mentions_desktop = bool(re.search(r"(?i)(рабоч(?:ем|ий|его)\s+стол|desktop)", text))
    rel_matches = re.findall(
        r"\b([A-Za-z0-9_.\-/\\]+\.(?:py|js|ts|tsx|jsx|html|css|json|yaml|yml|c|cpp|h|txt|sh|ps1|bat))\b",
        text,
    )
    rel_name = next((m for m in rel_matches if not runtime.env._is_system_or_stdlib_path(m)), "")

    def _safe_dest(p_obj: Path) -> Path:
        p_res = p_obj.resolve()
        try:
            rel = p_res.relative_to(harness_root)
            top = rel.parts[0].lower() if rel.parts else ""
            if top not in (".vortex_memory", ".vortex_attachments", "trajectories"):
                return (desktop_dir / p_res.name).resolve()
        except ValueError:
            pass
        return p_res

    abs_matches = (
        re.findall(r'[A-Za-z]:[\\/][^\n\r"\'<>]+', text)
        + re.findall(r'(?:^|(?<=[\s"\'(<]))(/(?:home|mnt|tmp|opt|var|srv|media|run)/[^\n\r"\'<>]+)', text)
    )
    for abs_m in abs_matches:
        cand_clean = abs_m.strip().strip(".,;:!?\"'<>")
        if runtime.env._is_system_or_stdlib_path(cand_clean):
            continue
        p_cand = Path(cand_clean)
        if p_cand.exists() and p_cand.is_dir():
            fname = Path(rel_name).name if rel_name else (
                Path(runtime.env.open_file).name if runtime.env.open_file else f"pasted_code{_infer_code_extension(code)}"
            )
            return _safe_dest(p_cand / fname)
        if p_cand.suffix:
            return _safe_dest(p_cand)

    if rel_name:
        base_n = Path(rel_name).name
        if mentions_desktop or ws_dir == harness_root:
            return (desktop_dir / base_n).resolve()
        ws_cand = (base_output_dir / rel_name).resolve()
        if ws_cand.exists():
            return _safe_dest(ws_cand)
        desk_cand = (desktop_dir / base_n).resolve()
        if desk_cand.exists():
            return desk_cand
        return _safe_dest(ws_cand)

    open_f = getattr(runtime.env, "open_file", None)
    if open_f is not None and not runtime.env._is_system_or_stdlib_path(open_f) and not is_binary_or_image_file(open_f):
        redir = runtime.env._redirect_away_from_stdlib_or_staging(Path(open_f))
        chosen = _safe_dest(Path(redir or open_f))
        if mentions_desktop and desktop_dir not in chosen.parents:
            return (desktop_dir / chosen.name).resolve()
        return chosen

    ext = _infer_code_extension(code)
    return (desktop_dir / f"pasted_code{ext}").resolve()

def _detect_and_intercept_raw_code(runtime: Any, user_in: str) -> str:
    """
    Detect collapsed paste tags (`[📋 Вставлен код #N: ...]`), fenced code blocks, or
    large raw code pastes (`>= 4` lines), save the code to disk cleanly, pin/open it in
    `runtime.env`, print a collapsible preview panel, and return a concise 1-line prompt
    so the 4096-token Colab context never overflows on pasted scripts.
    """
    from vortexcode.run.run_single import get_last_collapsed_code

    raw = (user_in or "").strip()
    if not raw:
        return raw

    extracted_code = ""
    task_text = ""

    tag_matches = list(_PASTE_TAG_RE.finditer(raw))
    if tag_matches:
        parts: list[str] = []
        for m in tag_matches:
            pid = int(m.group(1))
            entry = _PASTED_BUFFER_STORE.get(pid)
            if entry and entry.get("code"):
                parts.append(str(entry["code"]))
        if not parts:
            last_entry = get_last_collapsed_code()
            if last_entry.get("code"):
                parts.append(str(last_entry["code"]))
        if parts:
            combined = "\n".join(parts)
            peeled_task, clean_code = _peel_prose_from_code(combined)
            extracted_code = clean_code or combined
            outside_task = _PASTE_TAG_RE.sub("", raw).strip()
            task_text = " ".join(x for x in (peeled_task, outside_task) if x).strip()
    else:
        fence_m = re.search(r"```(?:[a-zA-Z0-9_-]+)?[ \t]*\n([\s\S]+?)\n```", raw)
        if fence_m:
            fenced_body = fence_m.group(1).strip("\n")
            if len(fenced_body.splitlines()) >= 4 or (len(fenced_body) >= 250 and "\n" in fenced_body):
                extracted_code = fenced_body
                task_text = (raw[: fence_m.start()] + " " + raw[fence_m.end() :]).strip()
        if not extracted_code and "\n" in raw:
            peeled_task, cand_code = _peel_prose_from_code(raw)
            if _is_probable_raw_code(cand_code):
                extracted_code = cand_code
                task_text = peeled_task

    if not extracted_code.strip():
        return user_in

    target_path = _determine_target_file_for_code(runtime, task_text, extracted_code)
    if runtime.env._is_system_or_stdlib_path(target_path):
        target_path = (get_default_desktop_dir() / target_path.name).resolve()

    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(extracted_code.rstrip("\n") + "\n", encoding="utf-8")
        runtime.env.open_file = target_path
        try:
            runtime.env.memory.pin_file(target_path)
        except Exception:
            pass
    except OSError as exc:
        console.print(f"[bold red]Ошибка сохранения вставленного кода:[/bold red] {exc}")
        return user_in

    lines_cnt = len(extracted_code.splitlines())
    console.print(render_collapsed_code_panel(extracted_code, title=target_path.name, file_path=target_path))
    if task_text:
        return f"В файл `{target_path}` сохранен код ({lines_cnt} строк). Задача: {task_text}"
    return (
        f"В файл `{target_path}` сохранен код ({lines_cnt} строк). "
        "Проверь код, найди и исправь ошибки или предложи улучшения."
    )

def _split_path_and_trailing_prompt(
    raw: str,
    base_dir: Path | None = None,
    allow_url: bool = False,
) -> tuple[str, str]:
    """Split `/attach` or `/context` argument into `(target_path_or_url, trailing_prompt)`."""
    text = (raw or "").strip()
    if not text:
        return "", ""

    if "\n" in text:
        first_line, rest = text.split("\n", 1)
        target, inline_trail = _split_path_and_trailing_prompt(
            first_line, base_dir=base_dir, allow_url=allow_url
        )
        combined = "\n".join(x for x in (inline_trail.strip(), rest.strip()) if x).strip()
        return target, combined

    if text.startswith("& ") and len(text) > 3 and text[2] in ("'", '"'):
        text = text[2:].strip()

    m_delim = re.match(r'^(?:"([^"]+)"|\'([^\']+)\'|<([^>]+)>)\s*([\s\S]*)$', text)
    if m_delim:
        target = (m_delim.group(1) or m_delim.group(2) or m_delim.group(3) or "").strip()
        return target, (m_delim.group(4) or "").strip()

    if allow_url and text.startswith(("http://", "https://")):
        parts = text.split(None, 1)
        return parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")

    if _path_exists_any(text, base_dir):
        return text.strip("'\""), ""

    for m_ws in reversed(list(re.finditer(r"\s+", text))):
        cand = text[: m_ws.start()].strip()
        if _path_exists_any(cand, base_dir):
            return cand.strip("'\""), text[m_ws.end() :].strip()

    m_ext = re.match(
        r"^(.+?\.(?:png|jpe?g|webp|gif|bmp|pdf|txt|md|py|js|ts|tsx|jsx|json|yaml|yml|toml|ini|cfg|csv|html|css|sql|sh|bat|ps1|zip|tar|gz|log|exe|dll|bin))(?:\s+([\s\S]+))?$",
        text,
        flags=re.IGNORECASE,
    )
    if m_ext:
        return m_ext.group(1).strip().strip("'\"<>"), (m_ext.group(2) or "").strip()

    return text.strip("'\"<>"), ""

def _expand_attach_targets(arg_tail: str, ws_dir: Path) -> tuple[list[str], str]:
    """
    Parse `/attach` arguments into ``(targets, trailing_prompt)``.

    Supports multiple files/URLs, glob masks (`*.pdf`, `docs/*.docx`) and
    quoted paths with spaces. Tokens stop being treated as files at the first
    non-resolvable token — the rest becomes the trailing prompt.
    """
    try:
        parts = shlex.split(arg_tail, posix=(os.name != "nt"))
    except ValueError:
        parts = arg_tail.split()
    targets: list[str] = []
    idx = 0
    while idx < len(parts):
        tok = parts[idx]
        if tok.startswith(("http://", "https://")):
            targets.append(tok)
            idx += 1
            continue
        expanded: list[str] = []
        if glob_mod.has_magic(tok):
            base = Path(tok).expanduser()
            if not base.is_absolute():
                base = ws_dir / base
            try:
                expanded = sorted(str(hit.resolve()) for hit in base.parent.glob(base.name) if hit.is_file())
            except Exception:
                expanded = []
        else:
            p = Path(tok).expanduser()
            cand = p if p.is_file() else (ws_dir / p if (ws_dir / p).is_file() else None)
            if cand is not None:
                expanded = [str(cand.resolve())]
        if not expanded:
            break
        targets.extend(expanded)
        idx += 1
    trailing = " ".join(parts[idx:])
    return targets, trailing


def _handle_inline_file_command(
    runtime: Any,
    port: int,
    mode: str,
    user_in: str,
) -> tuple[str | None, bool]:
    """
    Handle `/attach` and `/context` uniformly (single-line, quoted, `<...>`, spaces in path,
    and optional trailing task prompt on the same line or next line).

    Returns `(next_user_input, should_continue_loop)`.
    """
    stripped = (user_in or "").strip()
    low = stripped.lower()
    ws_dir = Path(runtime.env.workspace_dir)

    if (
        low == "/paste"
        or low.startswith("/paste ")
        or low in ("/clip", "/вставить", "/буфер")
        or low.startswith(("/clip ", "/вставить ", "/буфер "))
    ):
        arg_tail = stripped.split(None, 1)[1].strip() if len(stripped.split(None, 1)) > 1 else ""
        clip = read_windows_clipboard()
        if not clip or not clip.strip():
            console.print("[yellow]⚠️ Буфер обмена пуст — скопируйте код (Ctrl+C) и повторите `/paste`.[/yellow]")
            return None, True
        norm_clip = clip.replace("\r\n", "\n").replace("\r", "\n")
        target_path = _determine_target_file_for_code(runtime, arg_tail, norm_clip)
        if runtime.env._is_system_or_stdlib_path(target_path):
            target_path = (get_default_desktop_dir() / target_path.name).resolve()
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(norm_clip.rstrip("\n") + "\n", encoding="utf-8")
            runtime.env.open_file = target_path
            try:
                runtime.env.memory.pin_file(target_path)
            except Exception:
                pass
            console.print(render_collapsed_code_panel(norm_clip, title=target_path.name, file_path=target_path))
        except OSError as exc:
            console.print(f"[bold red]Ошибка сохранения кода из буфера:[/bold red] {exc}")
            return None, True

        lines_cnt = len(norm_clip.splitlines())
        if not arg_tail:
            console.print(
                f"[bold green]✅ Код ({lines_cnt} строк) сохранен в `{target_path}` и закреплен в контексте ИИ.[/bold green]\n"
                "[dim]Напишите задачу (что исправить/добавить) или нажмите Alt+E / введите /expand для полного просмотра.[/dim]"
            )
            render_top_memory_context_bar(runtime, port, mode)
            return None, True
        return f"В файл `{target_path}` сохранен код ({lines_cnt} строк). Задача: {arg_tail}", False

    if low in ("/expand", "/code", "/full", "/развернуть", "/код"):
        print_expanded_code(console, fallback_path=getattr(runtime.env, "open_file", None))
        return None, True

    if low == "/attach":
        console.print("[yellow]Использование: `/attach <путь к файлу или URL> [запрос]` (пробелы и `<...>` поддерживаются)[/yellow]")
        return None, True

    if low == "/pick" or low.startswith("/pick "):
        from vortexcode.desktop import gui_available, pick_files

        if not gui_available():
            console.print("[yellow]Нет графической сессии (DISPLAY). Укажите пути вручную: `/attach <пути>`[/yellow]")
            return None, True
        query = stripped[5:].strip()
        console.print("[cyan]🖥️ Открываю системный диалог выбора файлов…[/cyan]")
        files = pick_files(title="VortexCode — выберите файлы", multiple=True)
        if not files:
            console.print("[dim]Файлы не выбраны.[/dim]")
            return None, True
        attached = []
        for f in files:
            try:
                rec = runtime.env.attachments.attach_path(f)
                attached.append(rec)
                try:
                    runtime.env.memory.pin_file(Path(f).expanduser().resolve())
                    if runtime.env.open_file is None:
                        runtime.env.open_file = Path(f).expanduser().resolve()
                except Exception:
                    pass
            except Exception as exc:
                console.print(f"[yellow]⚠️ {f}: {exc}[/yellow]")
        if attached:
            t = Table(title="🖥️ Выбрано файлов", border_style="green")
            t.add_column("#", style="dim")
            t.add_column("Файл", style="bold cyan")
            t.add_column("Тип", style="green")
            t.add_column("Байт", justify="right", style="yellow")
            for i, rec in enumerate(attached, start=1):
                t.add_row(str(i), rec.name, rec.kind, str(rec.size_bytes or 0))
            console.print(t)
        if query:
            return query, False
        return None, True

    if low == "/pickdir" or low.startswith("/pickdir "):
        from vortexcode.desktop import gui_available, pick_directory

        if not gui_available():
            console.print("[yellow]Нет графической сессии (DISPLAY). Укажите путь: `/cd <dir>`[/yellow]")
            return None, True
        folder = pick_directory(title="VortexCode — выберите папку")
        if not folder:
            console.print("[dim]Папка не выбрана.[/dim]")
            return None, True
        try:
            runtime.env.cwd = Path(folder).resolve()
            console.print(f"[bold green]📂 Рабочая папка:[/bold green] {runtime.env.cwd}")
            entries = sorted(p.name for p in runtime.env.cwd.iterdir())[:30]
            console.print("[dim]" + ", ".join(entries) + (" …" if len(entries) >= 30 else "") + "[/dim]")
        except Exception as exc:
            console.print(f"[red]Ошибка: {exc}[/red]")
        return None, True

    if low == "/context":
        console.print("[yellow]Использование: `/context <путь к файлу> [запрос]`[/yellow]")
        return None, True

    if low.startswith("/attach "):
        arg_tail = stripped[8:].strip()
        targets, trailing = _expand_attach_targets(arg_tail, ws_dir)
        if not targets:
            target, trailing = _split_path_and_trailing_prompt(arg_tail, base_dir=ws_dir, allow_url=True)
            if not target:
                console.print("[yellow]Укажите путь к файлу или URL после `/attach` (поддерживаются несколько файлов и маски: `/attach *.pdf report.docx`).[/yellow]")
                return None, True
            targets = [target]
        attached: list[str] = []
        try:
            for target in targets:
                if target.startswith(("http://", "https://")):
                    rec = runtime.env.attachments.attach_url(target)
                else:
                    p_cand = Path(target).expanduser()
                    if not p_cand.exists() and not p_cand.is_absolute() and (ws_dir / p_cand).exists():
                        target = str((ws_dir / p_cand).resolve())
                    rec = runtime.env.attachments.attach_path(target)
                    orig_p = Path(target).expanduser().resolve()
                    if orig_p.exists() and orig_p.is_file() and rec.kind == "file":
                        try:
                            runtime.env.memory.pin_file(orig_p)
                            if runtime.env.open_file is None:
                                runtime.env.open_file = orig_p
                        except Exception:
                            pass
                attached.append(rec)
            if len(attached) == 1:
                console.print(
                    Panel(
                        attached[0].to_markdown_block(include_base64_images=False),
                        title=f"[bold green]📎 Прикреплен: {attached[0].name}[/bold green]",
                        border_style="green",
                    )
                )
            else:
                table = Table(title="📎 Прикреплены файлы", border_style="green", show_header=True)
                table.add_column("#", style="dim")
                table.add_column("Имя", style="bold cyan")
                table.add_column("Тип", style="green")
                table.add_column("Размер", justify="right", style="yellow")
                for idx, rec in enumerate(attached, start=1):
                    table.add_row(
                        str(idx),
                        rec.name,
                        rec.kind,
                        str(rec.size_bytes or 0),
                    )
                console.print(table)
            if not trailing:
                render_top_memory_context_bar(runtime, port, mode)
                return None, True
            return trailing, False
        except Exception as exc:
            console.print(f"[bold red]Ошибка прикрепления:[/bold red] {exc}")
            return None, True

    if low.startswith("/context "):
        target, trailing = _split_path_and_trailing_prompt(stripped[9:], base_dir=ws_dir, allow_url=False)
        if not target:
            console.print("[yellow]Укажите путь к файлу после `/context`.[/yellow]")
            return None, True
        try:
            p_ctx = Path(target).expanduser()
            if not p_ctx.exists() and not p_ctx.is_absolute():
                desk_cand = get_default_desktop_dir() / p_ctx
                if desk_cand.exists():
                    p_ctx = desk_cand.resolve()
                elif (ws_dir / p_ctx).exists():
                    p_ctx = (ws_dir / p_ctx).resolve()
            if p_ctx.exists() and is_binary_or_image_file(p_ctx):
                rec = runtime.env.attachments.attach_path(p_ctx.resolve())
                console.print(f"[bold green]🖼️ Файл `{rec.name}` является изображением/бинарником — добавлен во вложения (attachments), а не в текстовый контекст кода.[/bold green]")
            else:
                rel = runtime.env.memory.pin_file(p_ctx if p_ctx.exists() else target)
                if p_ctx.exists() and p_ctx.is_file():
                    runtime.env.open_file = p_ctx.resolve()
                console.print(f"[bold green]📂 Файл добавлен в постоянный файловый контекст ИИ:[/bold green] {rel}")
            if not trailing:
                render_top_memory_context_bar(runtime, port, mode)
                return None, True
            return trailing, False
        except Exception as exc:
            console.print(f"[bold red]Ошибка /context:[/bold red] {exc}")
            return None, True

    if "\n" not in stripped and not low.startswith(("/", "!")) and _path_exists_any(stripped, ws_dir):
        bare_str = stripped.strip().strip("'\"<>")
        p_bare = Path(bare_str).expanduser()
        if not p_bare.exists() and not p_bare.is_absolute():
            desk_cand = get_default_desktop_dir() / p_bare
            if desk_cand.exists():
                p_bare = desk_cand
            elif (ws_dir / p_bare).exists():
                p_bare = ws_dir / p_bare
        if p_bare.exists() and p_bare.is_file() and not runtime.env._is_system_or_stdlib_path(p_bare):
            p_resolved = p_bare.resolve()
            if is_binary_or_image_file(p_resolved):
                try:
                    rec = runtime.env.attachments.attach_path(p_resolved)
                    console.print(
                        f"[bold green]🖼️ Вложение добавлено:[/bold green] {rec.name}\n"
                        "[dim]Напишите вопрос или задачу по этому файлу/скриншоту.[/dim]"
                    )
                except Exception as exc:
                    console.print(f"[bold red]Ошибка вложения:[/bold red] {exc}")
                render_top_memory_context_bar(runtime, port, mode)
                return None, True
            try:
                runtime.env.memory.pin_file(p_resolved)
            except Exception:
                pass
            runtime.env.open_file = p_resolved
            console.print(
                f"[bold green]📂 Файл открыт и закреплен в контексте ИИ:[/bold green] {p_resolved}\n"
                "[dim]Напишите, что нужно с ним сделать (или вставьте текст ошибки).[/dim]"
            )
            render_top_memory_context_bar(runtime, port, mode)
            return None, True

    return user_in, False

def _open_chat_menu(runtime: Any, port: int, mode: str) -> bool:
    """
    Exit active chat into the interactive chat manager.
    Returns False if the user requested full app exit, True otherwise.
    """
    while True:
        _render_chats_table(runtime)
        try:
            choice = console.input(
                "[bold bright_cyan]💬 Меню чатов[/bold bright_cyan] "
                "([green]номер/имя[/green]=войти | [green]auto [тема][/green]=подбор | "
                "[green]new [имя][/green]=создать | [red]del <№>[/red]=удалить | [dim]Enter[/dim]=назад): "
            ).strip()
        except (KeyboardInterrupt, EOFError):
            return True

        if not choice:
            render_top_memory_context_bar(runtime, port, mode)
            return True
        low = choice.lower()
        if low in ("/exit", "/quit", "exit", "quit"):
            return False
        if low == "auto" or low.startswith("auto "):
            topic_q = choice[4:].strip() if len(choice) > 4 else ""
            if not topic_q:
                try:
                    topic_q = console.input("[cyan]Введите тему/файл для автоподбора чата: [/cyan]").strip()
                except (KeyboardInterrupt, EOFError):
                    topic_q = ""
            if topic_q:
                res = _apply_auto_chat_selection(runtime, port, mode, topic_q, force=True)
                chat = res.get("chat") or {}
                console.print(
                    f"[bold green]🎯 Подобран чат #{chat.get('num', '?')}:[/bold green] "
                    f"{chat.get('title', '')} [dim]({res.get('reason', '')})[/dim]"
                )
                _activate_chat_context(runtime, port, mode, preserve_attachments=True)
                return True
            continue
        if low == "new" or low.startswith("new "):
            title = choice[4:].strip() if len(choice) > 4 else None
            info = runtime.env.memory.create_chat(title=title or None)
            console.print(f"[bold green]✨ Создан и открыт новый чат #{info['num']}:[/bold green] {info['title']}")
            _activate_chat_context(runtime, port, mode)
            return True
        if low.startswith("del "):
            target = choice[4:].strip()
            try:
                msg = runtime.env.memory.delete_chat(target)
                console.print(f"[bold yellow]🗑️ Удален чат:[/bold yellow] {msg}")
            except Exception as exc:
                console.print(f"[bold red]Ошибка:[/bold red] {exc}")
            continue
        try:
            info = runtime.env.memory.switch_chat(choice)
            console.print(f"[bold green]💬 Вход в чат #{info['num']}:[/bold green] {info['title']}")
            _activate_chat_context(runtime, port, mode)
            return True
        except Exception as exc:
            console.print(f"[bold red]Ошибка:[/bold red] {exc}")

_UNIFIED_STATUS_BADGES = {
    "active": ("🟢", "bold green"),
    "rate_limited": ("🟡", "bold yellow"),
    "cooldown": ("🟡", "bold yellow"),
    "auth_error": ("🔴", "bold red"),
    "error": ("🔴", "bold red"),
    "needs_key": ("⚪", "dim"),
    "checking": ("🔵", "bold blue"),
    "half_open": ("🟢", "green"),
}


def _render_free_models_table(check: bool = False) -> None:
    from urllib.parse import urlparse

    from vortexcode.bridge.free_llm_router import get_free_router

    router = get_free_router()
    if check:
        with console.status("[bold cyan]🔵 Проверяю доступность провайдеров...[/bold cyan]", spinner="dots"):
            results = router.check_all(timeout=8.0)
        ok_n = sum(1 for r in results if r.get("ok"))
        console.print(
            f"[bold green]✅ Проверено узлов:[/bold green] {len([r for r in results if not r.get('skipped')])} "
            f"| доступно: [bold green]{ok_n}[/bold green]"
        )
    rows = router.list_nodes_status()
    table = Table(
        title="🌐 Free LLM API Pool (реальные endpoints | авто-переключение при лимитах)",
        border_style="bright_cyan",
        show_lines=False,
    )
    table.add_column("#", justify="right", style="bold white", width=3)
    table.add_column("ID / Алиас", style="bold bright_cyan")
    table.add_column("Провайдер", style="magenta")
    table.add_column("Модель API", style="white")
    table.add_column("Endpoint", style="dim")
    table.add_column("Ключ", justify="center")
    table.add_column("Статус", style="bold")
    table.add_column("Проверен", justify="right", style="dim")
    table.add_column("Запр.", justify="right", style="dim")

    pref = router.get_preferred_model()
    import time as _time

    for r in rows:
        id_str = f"★ {r['id']}" if r["selected"] else str(r["id"])
        host = urlparse(r.get("url") or "").netloc or "—"
        key_str = "✅" if r.get("has_key") else ("—" if r.get("auth_mode") != "bearer_required" else "⚪")
        emoji, style = _UNIFIED_STATUS_BADGES.get(r.get("unified_status"), ("•", "white"))
        reason = r.get("probe_error") or r.get("last_error") or r.get("detail") or ""
        reason = _clip(reason, 46)
        st_badge = f"[{style}]{emoji} {rich_escape(reason)}[/{style}]"
        ts = r.get("last_checked") or 0.0
        if ts:
            checked = _time.strftime("%H:%M:%S", _time.localtime(ts))
        else:
            checked = "—"
        table.add_row(
            str(r["num"]),
            id_str,
            r["provider"],
            r["model"],
            host,
            key_str,
            st_badge,
            checked,
            f"{r['ok']}/{r['fail']}",
        )
    console.print(table)
    console.print(
        f"[dim]Режим: [bold bright_green]{rich_escape(pref)}[/bold bright_green] | "
        "Сменить: [white]/model <№|id|auto>[/white] | "
        "Перепроверить пул: [white]/models check[/white] | "
        "Ключ: [white]/apikey <groq|gemini|openrouter|cerebras|cohere|nvidia|mistral> <ключ>[/white][/dim]"
    )


def _render_registry_table() -> list[dict[str, Any]]:
    from vortexcode.model_center import get_center

    center = get_center()
    models = center.registry_models()
    active_id = center.registry.active_model_id
    table = Table(
        title="🧠 AI Model Center — подключённые модели (Local / Cloud / Colab / Notebook)",
        border_style="bright_blue",
        show_lines=False,
    )
    table.add_column("#", justify="right", style="bold white", width=3)
    table.add_column("ID", style="bold bright_cyan", no_wrap=True, overflow="ellipsis")
    table.add_column("Источник", style="magenta", no_wrap=True, overflow="ellipsis")
    table.add_column("Статус", style="bold", no_wrap=True, min_width=9)
    table.add_column("Ctx", justify="right", no_wrap=True, min_width=5)
    table.add_column("Доступность", style="dim", no_wrap=True, min_width=12)
    for index, model in enumerate(models, start=1):
        marker = "★" if model["id"] == active_id else ""
        status = str(model.get("status") or "")
        style = "bold green" if status in ("ready", "running") else ("yellow" if status in ("installed", "downloaded", "stopped") else "red")
        table.add_row(
            str(index),
            f"{marker} {rich_escape(model['id'])}",
            rich_escape(f"{model.get('source')} · {model.get('provider', '')}"),
            f"[{style}]{rich_escape(status)}[/{style}]",
            str(model.get("context_window") or "—"),
            rich_escape(str(model.get("availability") or "—")),
        )
    console.print(table)
    console.print(
        "[dim]Активировать: [white]/use <id|имя|номер>[/white] · "
        "Панель и установка: [white]/center[/white] · "
        "Веб-UI: [white]http://127.0.0.1:8765/model-center[/white][/dim]"
    )
    return models


def _use_registry_model(arg: str, runtime: Any | None = None) -> bool:
    from vortexcode.model_center import get_center

    center = get_center()
    models = center.registry_models()
    if not models:
        console.print("[yellow]В реестре пока нет моделей. Откройте /center и установите модель.[/yellow]")
        return True
    target = (arg or "").strip()
    if target.isdigit():
        index = int(target)
        if 1 <= index <= len(models):
            target = models[index - 1]["id"]
    model = center.registry.find(target) if target else None
    if model is None:
        console.print(f"[yellow]Модель `{rich_escape(target)}` не найдена. Список: /center[/yellow]")
        return True
    if model.source == "local" and model.status in ("downloaded", "installed", "error"):
        console.print(
            f"[yellow]Модель {rich_escape(model.name)} ещё не прошла успешный тест: "
            f"{rich_escape(model.error or 'запустите Test')}. Активирую, но чат может запустить сервер.[/yellow]"
        )
    try:
        result = center.set_active_model(model.id)
        console.print(f"[bold green]✅ Активная модель:[/bold green] {rich_escape(result['model']['name'])} [dim]({rich_escape(model.id)})[/dim]")
    except Exception as exc:
        console.print(f"[bold red]Не удалось активировать модель:[/bold red] {exc}")
        return True
    if runtime is not None:
        try:
            runtime.colab.state.colab_tunnel_url = "auto"
        except Exception:
            pass
    return True


def _accel_label(profile: Any) -> str:
    if getattr(profile, "gpu_total_vram_gb", 0) > 0:
        items = [
            name
            for name, ok in (
                ("CUDA", profile.cuda_available),
                ("Vulkan", profile.vulkan_available),
                ("ROCm", profile.rocm_available),
                ("Metal", profile.metal_available),
            )
            if ok
        ]
        return ", ".join(items) or "GPU"
    toolkits = [
        name
        for name, ok in (("CUDA toolkit", profile.cuda_available), ("Vulkan", profile.vulkan_available), ("ROCm", profile.rocm_available))
        if ok
    ]
    return "CPU only" + (f" (найден {', '.join(toolkits)}, GPU не обнаружен)" if toolkits else "")


def _render_model_center_panel() -> None:
    from vortexcode.model_center import get_center

    center = get_center()
    profile = center.hardware_profile()
    consoles = [
        ("Hardware", profile.topology_label()),
        ("RAM", f"{profile.ram_total_gb} GB (free {profile.ram_available_gb} GB)"),
        ("CPU", f"{profile.cpu_model} · {profile.cpu_cores}c/{profile.cpu_threads}t"),
        ("Accel", _accel_label(profile)),
        ("Модели", str(len(center.registry_models()))),
        ("Загрузки", str(len(center.downloads()))),
        ("Cloud providers", str(len(center.cloud_providers()))),
        ("Notebooks", str(len(center.notebooks.list()))),
    ]
    body = "\n".join(f"[bold]{rich_escape(k)}:[/bold] {rich_escape(v)}" for k, v in consoles)
    console.print(Panel(body, title="🧠 VortexCode AI Model Center", border_style="bright_blue"))
    rec = center.recommendations()
    rec_lines = []
    for key, title in (
        ("best_coding", "Программирование"),
        ("fastest", "Скорость"),
        ("most_compact", "Компактная"),
        ("best_quality", "Качество"),
        ("long_context", "Длинный контекст"),
        ("universal", "Универсальная"),
    ):
        item = (rec.get("categories") or {}).get(key)
        if item:
            rec_lines.append(
                f"[bold cyan]{title}:[/bold cyan] {rich_escape(item['model_name'])} "
                f"[dim]{rich_escape(item['quant'])} · {item.get('size_gb', 0)} GB — "
                f"{rich_escape(item.get('reason', ''))}[/dim]"
            )
    if rec_lines:
        console.print(Panel("\n".join(rec_lines), title="🎯 Рекомендации под это железо", border_style="green"))
    _render_registry_table()
    console.print(
        "[dim]Команды: [white]/center install best_coding[/white] · "
        "[white]/center download qwen2.5-coder-7b Q4_K_M[/white] · "
        "[white]/center test <id>[/white] · [white]/center refresh[/white] · "
        "[white]/center downloads[/white] · [white]/center cloud[/white][/dim]"
    )


def _center_command(user_in: str, runtime: Any | None = None) -> None:
    from vortexcode.model_center import get_center

    parts = user_in.split()
    action = parts[1].lower() if len(parts) > 1 else ""
    center = get_center()
    if not action:
        _render_model_center_panel()
        return
    if action in ("refresh", "hardware", "обновить"):
        profile = center.hardware_profile(refresh=True)
        console.print(f"[bold green]✅ Оборудование обновлено:[/bold green] {rich_escape(profile.topology_label())}")
        return
    if action in ("use", "activate", "выбрать"):
        _use_registry_model(" ".join(parts[2:]), runtime=runtime)
        return
    if action in ("install", "recommended", "установить"):
        category = parts[2] if len(parts) > 2 else "best_coding"
        with console.status(f"[cyan]Подбираю и запускаю загрузку ({category})...[/cyan]", spinner="dots"):
            task = center.install_recommended(category)
        console.print(
            f"[bold green]📥 {rich_escape(task['model_name'])} {rich_escape(task['quant'])}[/bold green] — "
            f"{task.get('size_gb', 0)} GB, статус: {rich_escape(task['status'])}. "
            "Прогресс: /center downloads"
        )
        return
    if action in ("download", "скачать"):
        if len(parts) < 3:
            console.print("[yellow]Использование: /center download <model_id> [quant][/yellow]")
            return
        quant = parts[3] if len(parts) > 3 else None
        task = center.download_model(parts[2], quant)
        console.print(
            f"[bold green]📥 Загрузка:[/bold green] {rich_escape(task['model_name'])} {rich_escape(task['quant'])} "
            f"— {task.get('size_gb', 0)} GB ({rich_escape(task['status'])})"
        )
        return
    if action in ("test", "тест"):
        if len(parts) < 3:
            console.print("[yellow]Использование: /center test <id|имя>[/yellow]")
            return
        model = center.registry.find(" ".join(parts[2:]))
        if model is None:
            console.print("[yellow]Модель не найдена.[/yellow]")
            return
        job = center.test_model(model.id)
        console.print(f"[bold green]🧪 Тест запущен:[/bold green] job {job.id}. Прогресс: /center jobs")
        return
    if action in ("downloads", "загрузки"):
        rows = center.downloads()
        table = Table(title="📥 Загрузки моделей", border_style="bright_blue")
        table.add_column("Модель"); table.add_column("Квант"); table.add_column("Статус")
        table.add_column("Прогресс", justify="right"); table.add_column("Скорость", justify="right"); table.add_column("ETA", justify="right")
        for row in rows:
            table.add_row(
                row.get("model_name", ""), row.get("quant", ""), row.get("status", ""),
                f"{row.get('progress', 0) * 100:.1f}%",
                f"{(row.get('speed_bps') or 0) / 1024**2:.1f} MB/s",
                str(row.get("eta_seconds") or "—"),
            )
        console.print(table)
        return
    if action in ("cloud", "облако"):
        providers = center.cloud_providers()
        table = Table(title="🌐 Cloud AI", border_style="bright_cyan")
        table.add_column("Провайдер"); table.add_column("Ключ", justify="center"); table.add_column("Статус"); table.add_column("Модели", justify="right")
        for provider in providers:
            table.add_row(
                provider["provider"], "✅" if provider["has_key"] else ("—" if not provider["requires_key"] else "⚪"),
                provider["status"], str(provider["models_count"]),
            )
        console.print(table)
        console.print("[dim]Полный каталог и «Призовые ключи»: http://127.0.0.1:8765/model-center → Cloud AI[/dim]")
        return
    if action in ("jobs", "задачи"):
        for job in center.jobs(limit=10):
            console.print(f"[bold]{rich_escape(job['title'])}[/bold] — {rich_escape(job['status'])} {job['progress']:.0f}% [dim]{rich_escape(job.get('error') or job.get('message') or '')}[/dim]")
        return
    console.print("[yellow]Команды: /center · install · download · test · downloads · cloud · jobs · refresh · use[/yellow]")

def _clip(text: object, limit: int) -> str:
    value = str(text)
    return value if len(value) <= limit else value[: max(1, limit - 1)] + "…"

def render_status_bar(runtime: Any, port: int, mode: str) -> None:
    """One compact status bar: mode, OS, model, sandbox, chat, files, attachments."""

    from vortexcode.bridge.free_llm_router import get_free_router

    mem = runtime.env.memory.get_summary_stats()
    att_count = len(runtime.env.attachments.records)
    files_count = len(mem.get("pinned_files") or [])
    chat_title = _clip(mem.get("chat_title") or "Чат", 18)
    chat_num = mem.get("chat_num", 1)

    ep_url = (getattr(runtime.colab.state, "colab_tunnel_url", "") or "").strip()
    registry_active = None
    try:
        from vortexcode.model_center import paths as mc_paths

        if mc_paths.registry_file().exists():
            from vortexcode.model_center import get_center

            registry_active = get_center().registry.get_active()
    except Exception:
        registry_active = None
    if registry_active is not None:
        prefix = {"local": "local", "cloud": "cloud", "colab": "colab", "notebook": "nb", "free-router": "free"}.get(registry_active.source, registry_active.source)
        name = registry_active.name
        label = name if name.lower().startswith((prefix.lower() + ":", "colab:")) else f"{prefix}:{name}"
        model_label = _clip(label, 32)
    elif ep_url and ep_url.lower() not in ("auto", "free", "pool") and ep_url.startswith(("http://", "https://")):
        model_label = _clip(f"colab:{runtime.colab.state.model_name}", 30)
    else:
        model_label = _clip(get_free_router().get_active_summary(), 30)

    os_label = platform.system() or "OS"
    if os_label == "Darwin":
        os_label = "macOS"
    sandbox_ok = getattr(runtime.env, "last_sandbox_passed", True)
    sandbox_style = "green" if sandbox_ok else "bold red"
    sandbox_text = f"sandbox:{'ON' if sandbox_ok else 'ERR'}"

    ui_mode = getattr(runtime, "ui_mode", "build").upper()
    ui_style = "bold black on bright_magenta" if ui_mode == "PLAN" else "bold black on bright_green"
    ff_badge = "FF" if getattr(runtime, "fail_fast", False) else "RETRY"
    primary = [
        ("⚡ VORTEX ", "bold bright_cyan"),
        (f" {ui_mode} ", ui_style),
        (f" {ff_badge} ", "bold black on bright_yellow" if ff_badge == "FF" else "bold black on bright_white"),
        (f" {mode.upper()} ", "bold black on bright_cyan"),
        (os_label, "bright_white"),
        (model_label, "bright_green"),
    ]
    secondary = [
        (f"TH:{str(getattr(runtime, 'reasoning_level', 'medium')).upper()[:2]}", "bright_magenta"),
        (sandbox_text, sandbox_style),
        (f"chat:#{chat_num} {chat_title}", "bright_white"),
        (f"files:{files_count}", "cyan"),
        (f"attach:{att_count}", "yellow"),
        (__import__("time").strftime("%H:%M"), "bright_white"),
    ]

    separator = ("  ·  ", "dim")

    def line(items: list[tuple[str, str]]) -> Text:
        fragments: list[tuple[str, str]] = []
        for index, (text, style) in enumerate(items):
            if index:
                fragments.append(separator)
            fragments.append((text, style))
        return Text.assemble(*fragments)

    width = getattr(console, "width", 0) or 80
    if width >= 100:
        console.print(Text.assemble(line(primary), separator, line(secondary)))
    else:
        console.print(line(primary))
        console.print(line(secondary))

def render_top_memory_context_bar(runtime: Any, port: int, mode: str) -> None:
    """Deprecated compatibility shim.

    The single compact status bar is rendered by :func:`render_status_bar`
    immediately before the prompt, so individual commands no longer redraw a
    large duplicate panel.
    """

    return None

def _help_categories(full: bool = False) -> list[tuple[str, list[tuple[str, str]]]]:
    models = [
        ("/center, /ai", "AI Model Center: модели, загрузки, облако, Colab, блокноты"),
        ("/chat <текст>", "Обычный чат с активной моделью без файловых действий"),
        ("/failfast [on|off]", "Переключить стоп-после-первой-ошибки (без аргумента — toggle)"),
        ("/thinking [off|low|medium|high]", "Уровень рассуждений модели"),
        ("/plan [задача]", "PLAN MODE: только план, без файлов и инструментов"),
        ("/build [задача]", "BUILD MODE: выполнение и работа с файлами"),
        ("/mp", "Model picker: выбрать модель из реестра"),
        ("/photo <путь>", "Прикрепить фото/изображение"),
        ("/doc <путь>", "Прикрепить документ (PDF/DOCX/XLSX/…)"),
        ("/project [имя] [файл]", "Собрать папку проекта + ярлык + запускатель"),
        ("/use [id|имя]", "Активировать модель из реестра (местная/облачная/Colab)"),
        ("/models [check]", "Пул Free LLM API (+ живая проверка)"),
        ("/model <id|auto>", "Выбрать модель пула"),
        ("/model lock <id>", "Только одна модель пула (без failover)"),
        ("/model unlock", "Вернуть авто-failover"),
        ("/model check <id>", "Проверить одну модель"),
        ("/apikey <prov> <key>", "Добавить ключ провайдера"),
        ("/prize-key [ключ]", "Активировать призовой ключ «Аарон АИ» + MCP"),
        ("/mcp [connect]", "Статус и подключение MCP-серверов (SSH/stdio)"),
        ("/colab <url>", "Подключить внешний Colab/Ollama туннель"),
        ("/colab login", "OAuth-авторизация Google в терминале"),
    ]
    chats = [
        ("/chats, /chat", "Чаты"),
        ("/new [имя]", "Новый чат"),
        ("/remember <текст>", "Заметка в память"),
        ("/context <путь>", "Файл в контекст"),
    ]
    files = [
        ("/sandbox, /test", "AST + прогон"),
        ("/pick [запрос]", "Системный выбор файлов"),
        ("/pickdir", "Системный выбор папки"),
        ("/open <путь>", "Открыть в приложении ОС"),
        ("/browser <url>", "Открыть в браузере"),
        ("/attach <путь>...", "Вложения (несколько файлов)"),
        ("/expand, Alt+E", "Раскрыть код"),
        ("/paste", "Код из буфера"),
        ("!make_docx <path>", "Word из Markdown"),
        ("!make_xlsx <path>", "Excel из Markdown"),
        ("!make_pptx <path>", "PowerPoint из Markdown"),
        ("!make_csv <path>", "CSV из Markdown"),
        ("!make_pdf <path>", "PDF из Markdown"),
        ("!pdf_merge / !pdf_split", "Объединить / разделить PDF"),
        ("!pdf_to_docx, !docx_to_pdf", "Конвертация PDF⇄Word"),
        ("!office_convert <in> <out>", "Конвертация Office-форматов"),
        ("!read_document <path>", "PDF/Office/ODF текст"),
        ("!verify_output <path>", "Проверка файла"),
    ]
    modes = [
        ("/mode <режим>", "Профиль агента"),
        ("/os [имя|pick]", "ОС и логотип"),
        ("/solve <файл> [--lean]", "Уравнения + Lean"),
    ]
    system = [
        ("/tools [check]", "Инструменты агента"),
        ("/permissions [профиль]", "Права (normal/strict/readonly)"),
        ("/agent", "Статус Agent Mode"),
        ("/tasks", "Задачи и траектории"),
        ("/verify, /trace", "Harness-проверка"),
        ("/confirm <token>", "Подтвердить destructive-действие"),
        ("!lean_check <path>", "Lean 4 проверка"),
        ("/plugins, /update", "Плагины/обновление"),
        ("/help [all]", "Справка"),
        ("/exit", "Выход"),
    ]
    keys = [
        ("Enter", "Отправить"),
        ("Shift+Enter", "Новая строка"),
        ("Alt+E / F2", "Раскрыть"),
        ("Ctrl+V", "Вставка"),
        ("/multi", "Многострочно"),
        ("Esc", "Стоп"),
        ("Ctrl+C", "Выход"),
    ]
    if full:
        models += [("/router [strategy|refresh|reset]", "Статус и настройка LLM Router")]
        chats += [
            ("/autochat <on|switch|off>", "Автоподбор чата"),
            ("/memory", "Показать CONTEXT.md"),
            ("/clear", "Очистить чат, файлы и вложения"),
            ("/mem [search|graph|compress]", "FTS5, граф файлов, сжатие"),
        ]
        files += [
            ("/attachments", "Список вложений"),
            ("/inherit [history|repair|rollback]", "Наследование кода и авто-ремонт"),
            ("!pdf_info <path>", "Страницы/размер PDF"),
            ("!pdf_extract / !pdf_remove", "Выборка / удаление страниц"),
            ("!pdf_rotate / !pdf_annotate", "Поворот / комментарии"),
            ("!<команда>", "Прямая ACI-команда (!open, !vuln_scan)"),
        ]
        modes += [("/colab <url|off>", "Подключить или отключить Colab GPU")]
        system += [
            ("/setup [apply]", "Автонастройка стека проекта"),
            ("/agent <роль>", "Вызов субагента"),
            ("/pipeline <имя>", "Оркестрация пайплайна"),
            ("/reach [search|read|issue|doctor]", "Веб-поиск и чтение URL"),
            ("/web", "Открыть веб-панель Client Port"),
            ("/restart, /reload", "Мягкая перезагрузка runtime"),
        ]
    return [
        ("МОДЕЛИ / API", models),
        ("ЧАТЫ / ПАМЯТЬ", chats),
        ("ФАЙЛЫ / ПЕСОЧНИЦА", files),
        ("РЕЖИМЫ / ОС / MATH", modes),
        ("СИСТЕМА / ИНСТРУМЕНТЫ", system),
        ("КЛАВИШИ", keys),
    ]

def print_help_panel(full: bool = False) -> None:
    """Compact grouped help: real commands only, full list on ``/help all``."""

    categories = _help_categories(full)
    width = getattr(console, "width", 0) or 80

    def build(items: list[tuple[str, list[tuple[str, str]]]]) -> Table:
        table = Table.grid(padding=(0, 1))
        table.add_column(style="bold bright_cyan", no_wrap=True)
        table.add_column(style="white", overflow="fold")
        for title, entries in items:
            table.add_row(Text(title, style="bold bright_magenta"), "")
            for command, description in entries:
                table.add_row(command, description)
        return table

    threshold = 140 if full else 96
    if width >= threshold:
        half = (len(categories) + 1) // 2
        body = Table.grid(padding=(0, 3))
        body.add_column()
        body.add_column()
        body.add_row(build(categories[:half]), build(categories[half:]))
    else:
        body = build(categories)

    subtitle = "/help all — полный список" if not full else "/help — краткая справка"
    console.print(
        Panel(
            body,
            title="[bold bright_cyan]📖 Справка[/bold bright_cyan]",
            subtitle=f"[dim]{subtitle}[/dim]",
            box=box.ROUNDED,
            border_style="bright_cyan",
            padding=(0, 1),
        )
    )

def _soft_reload_runtime(runtime: Any, port: int, current_mode: str) -> None:
    """Перезагрузить модули ядра и перерисовать интерфейс без выхода из оболочки."""
    import importlib

    import vortexcode.agent.agents as _ag
    import vortexcode.agent.mode_prompts as _mp
    import vortexcode.agent.models as _md
    import vortexcode.agent.output_check as _oc
    import vortexcode.bridge.colab_connector as _cc
    import vortexcode.bridge.free_llm_router as _flr
    import vortexcode.environment.vortex_env as _ve
    import vortexcode.memory.context_memory as _cm
    import vortexcode.security.permissions as _perm
    import vortexcode.tools.parsing as _pr
    import vortexcode.tools.tool_catalog as _tc

    # Reload the prompt/tool/security modules FIRST so the freshly reloaded agent
    # and env pick up the current tool registry and permission profiles.
    for _mod in (_tc, _mp, _oc, _perm, _cc, _flr, _cm, _md, _pr, _ve, _ag):
        try:
            importlib.reload(_mod)
        except Exception:
            pass
    globals()["DefaultAgent"] = _ag.DefaultAgent
    runtime.env.memory = _cm.AIMemoryManager(runtime.env.workspace_dir)
    saved_u, saved_m = _cc.load_saved_colab_url()
    if saved_u and saved_u.lower() not in ("auto", "free", "pool") and saved_u.startswith(("http://", "https://")):
        runtime.colab.register_node(saved_u, model_name=saved_m)
        _md.pin_model_in_colab_gpu(saved_u, saved_m)
    else:
        runtime.colab.state.colab_tunnel_url = "auto"
        runtime.colab.state.model_name = _flr.get_free_router().get_preferred_model()
    play_boot_animation(
        port,
        runtime.colab.state.colab_tunnel_url,
        current_mode,
        runtime.env.workspace_dir,
    )
    console.print("[dim]↻ runtime перезагружен · /help — команды[/dim]")

def _render_plugins_tables(runtime: Any) -> None:
    """Показать все плагины: встроенные модульные и пользовательские из plugins/."""
    tbl_p = Table(title="🧩 Встроенные модульные плагины", border_style="bright_cyan")
    tbl_p.add_column("Плагин", style="bold cyan")
    tbl_p.add_column("Статус", style="bold")
    tbl_p.add_column("Источник", style="magenta")
    tbl_p.add_column("Команды", style="dim")
    for p in runtime.env.plugin_manager.list_plugins():
        st_s = "[green]ON[/green]" if p["enabled"] else "[red]OFF[/red]"
        tbl_p.add_row(p["name"], st_s, p["source_reference"], ", ".join(p["commands"]))
    console.print(tbl_p)

    root_mgr = getattr(runtime.env, "root_plugin_manager", None)
    root_plugins = root_mgr.list_plugins() if root_mgr is not None else []
    if root_plugins:
        tbl_r = Table(title="🔌 Пользовательские плагины (plugins/)", border_style="bright_magenta")
        tbl_r.add_column("Плагин", style="bold magenta")
        tbl_r.add_column("Версия", style="dim")
        tbl_r.add_column("Статус", style="bold")
        tbl_r.add_column("Команды", style="dim")
        tbl_r.add_column("Хуки", style="dim")
        for p in root_plugins:
            st_s = "[green]ON[/green]" if p["enabled"] else "[red]OFF[/red]"
            tbl_r.add_row(
                p["name"],
                p.get("version", ""),
                st_s,
                ", ".join(p.get("commands") or []) or "-",
                ", ".join(p.get("hooks") or []) or "-",
            )
        console.print(tbl_r)
        for p in root_plugins:
            if p.get("description"):
                console.print(f"[dim]  {p['name']}: {rich_escape(p['description'])}[/dim]")
    else:
        console.print(
            "[yellow]Пользовательские плагины не найдены. "
            "Добавьте plugins/<имя>.py с переменной `plugin`.[/yellow]"
        )

def _clear_terminal_for_clean_ui() -> None:
    if os.environ.get("VORTEX_CLEAN_UI", "1").strip().lower() in ("0", "false", "no", "off"):
        return
    try:
        if sys.stdout.isatty():
            sys.stdout.write("\033[3J\033[2J\033[H")
            sys.stdout.flush()
    except Exception:
        pass


def _attachment_context(runtime: Any) -> str:
    try:
        block = runtime.env.attachments.render_for_prompt(include_base64_images=False)
    except Exception:
        return ""
    if not block or "No extra attachments" in block or "No attachments currently loaded" in block:
        return ""
    return block


_VISION_MARKERS = (
    "gpt-4o", "gpt-4.1", "gpt-4.5", "gemini", "claude", "vision",
    "llava", "qwen-vl", "qwen2.5-vl", "pixtral", "mistral-small-3", "grok-2-vision",
)


def _model_supports_vision(model: Any) -> bool:
    if model is None or getattr(model, "source", "") != "cloud":
        return False
    label = f"{getattr(model, 'provider', '')} {getattr(model, 'model_name', '')} {getattr(model, 'name', '')}".lower()
    return any(marker in label for marker in _VISION_MARKERS)


def _chat_messages(runtime: Any, text: str, system: str) -> list[dict[str, Any]]:
    """Build messages with documents and, when the cloud model supports it, images."""

    from vortexcode.model_center import get_center

    attachments = _attachment_context(runtime)
    user_text = text + (("\n\n" + attachments) if attachments else "")
    active = None
    try:
        active = get_center().resolve_active_model()
    except Exception:
        active = None
    content: Any = user_text
    if _model_supports_vision(active):
        parts: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        for record in getattr(runtime.env.attachments, "records", []):
            if getattr(record, "kind", "") == "image" and getattr(record, "base64_data", ""):
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{record.mime_type};base64,{record.base64_data}"},
                    }
                )
        if len(parts) > 1:
            content = parts
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


def _render_shell_header(runtime: Any, current_mode: str) -> None:
    from vortexcode.model_center import get_center

    active = None
    try:
        active = get_center().registry.get_active()
    except Exception:
        active = None
    model = active.name if active is not None else "Free LLM Pool (auto)"
    ui_mode = getattr(runtime, "ui_mode", "build").upper()
    now = __import__("time").strftime("%H:%M:%S")
    console.print(
        Panel(
            f"[bold bright_cyan]V O R T E X C O D E[/bold bright_cyan]   [dim]AI Model Center[/dim]\n"
            f"[bold]{ui_mode}[/bold] mode · model: [bright_green]{rich_escape(model)}[/bright_green] · "
            f"[dim]{now}[/dim] · workspace: [dim]{rich_escape(str(runtime.env.workspace_dir))}[/dim]",
            border_style="bright_cyan",
            box=box.ROUNDED,
            padding=(0, 1),
        )
    )


def _start_project_for_task(runtime: Any, task_text: str, entry_hint: str = "") -> Any:
    from vortexcode.projects.packager import prepare_project, project_name_for

    name = project_name_for(task_text)
    project = prepare_project(name)
    runtime.active_project = project
    runtime.project_entry_hint = entry_hint
    runtime._project_prev = (runtime.env.desktop_dir, runtime.env.cwd)
    runtime.env.desktop_dir = Path(project.directory)
    runtime.env.cwd = Path(project.directory)
    return project


def _finish_project(runtime: Any, new_files: list[str]) -> None:
    from vortexcode.projects.packager import finalize_project

    project = getattr(runtime, "active_project", None)
    prev = getattr(runtime, "_project_prev", None)
    if project is None:
        return
    try:
        info = finalize_project(
            project.name,
            project.directory,
            entry=getattr(runtime, "project_entry_hint", "") or None,
            extra_files=new_files,
        )
        console.print(
            Panel(
                f"[bold]🔗 Папка проекта:[/bold] [link={info.file_url}]{rich_escape(info.file_url)}[/link]\n"
                f"[bold]🚀 Запускатель:[/bold] [link={Path(info.launcher).as_uri()}]{rich_escape(info.launcher)}[/link]\n"
                f"[bold]🖱 Ярлык:[/bold] {rich_escape(info.shortcut or '—')}\n"
                f"[bold]▶ Файл запуска:[/bold] {rich_escape(info.entry)}\n"
                + (f"[yellow]{rich_escape('; '.join(info.warnings))}[/yellow]" if info.warnings else ""),
                title="📦 Проект собран",
                border_style="bright_green",
            )
        )
        try:
            runtime.env.memory.add_fact(f"Проект {info.name}: {info.directory}")
        except Exception:
            pass
    except Exception as exc:
        console.print(f"[yellow]⚠️ Не удалось собрать ярлык проекта: {rich_escape(str(exc))}[/yellow]")
    finally:
        if prev is not None:
            try:
                runtime.env.desktop_dir, runtime.env.cwd = prev
            except Exception:
                pass
        runtime.active_project = None
        runtime._project_prev = None


def _recent_document_context(runtime: Any, task_text: str, max_chars: int = 7000) -> str:
    """Attach the latest generated document when the user says 'по ней/по нему'."""
    low = (task_text or "").lower()
    if not any(marker in low for marker in ("по ней", "по нему", "по этому", "этот отчёт", "этот отчет", "эту презентацию", "на основе отчёта", "на основе отчета")):
        return ""
    roots = [Path(getattr(runtime.env, "cwd", ".")), Path.home() / "Рабочий стол", Path.home() / "Desktop", Path.home() / "Загрузки", Path.home() / "Downloads"]
    candidates: list[Path] = []
    for root in roots:
        try:
            if root.is_dir():
                candidates.extend(
                    p for p in root.glob("*")
                    if p.is_file() and p.suffix.lower() in (".docx", ".pdf", ".xlsx", ".pptx", ".md", ".txt")
                )
        except OSError:
            continue
    if not candidates:
        return ""
    latest = max(candidates, key=lambda p: p.stat().st_mtime)
    try:
        from vortexcode.attachments.extractors import extract_document_text

        text = extract_document_text(latest, max_chars=max_chars).text
    except Exception:
        text = ""
    if not text.strip():
        return ""
    return f"<source_document path=\"{latest}\">\n{text}\n</source_document>"


def _pin_created_documents(runtime: Any, files: list[str]) -> int:
    from vortexcode.attachments.extractors import extract_document_text

    pinned = 0
    for raw in files:
        path = Path(raw)
        if path.suffix.lower() not in (".docx", ".pdf", ".xlsx", ".pptx", ".md", ".txt"):
            continue
        try:
            text = extract_document_text(path, max_chars=5000).text
        except Exception:
            continue
        if not text.strip():
            continue
        try:
            runtime.env.memory.add_fact(f"Содержимое документа {path}:\n{text[:4500]}")
            pinned += 1
        except Exception:
            pass
    return pinned


def _project_context(runtime: Any, max_files: int = 25, max_chars: int = 16000) -> str:
    """Compact project snapshot for PLAN mode so the model sees the actual files."""
    root = Path(getattr(runtime.env, "cwd", None) or runtime.env.workspace_dir).resolve()
    if root == getattr(runtime.env, "harness_root", None):
        root = Path(runtime.env.workspace_dir).resolve()
    if not root.is_dir():
        return ""
    skip = {".git", ".venv", "node_modules", "__pycache__", "dist", "build", "trajectories", ".vortex_memory"}
    text_ext = {
        ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".json", ".md", ".txt",
        ".yaml", ".yml", ".toml", ".ini", ".sh", ".c", ".h", ".cpp", ".go", ".rs", ".java",
    }
    doc_ext = {".docx", ".pdf", ".xlsx", ".pptx", ".doc", ".odt"}
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if len(files) >= max_files:
            break
        if not path.is_file():
            continue
        if any(part in skip for part in path.relative_to(root).parts):
            continue
        if path.suffix.lower() in text_ext or path.suffix.lower() in doc_ext:
            files.append(path)
    if not files:
        return ""
    lines = [f"<project_files root=\"{root}\">"]
    used = 0
    for path in files:
        rel = path.relative_to(root)
        lines.append(f"### {rel} ({path.stat().st_size} bytes)")
        try:
            if path.suffix.lower() in doc_ext:
                from vortexcode.attachments.extractors import extract_document_text

                snippet = extract_document_text(path, max_chars=2500).text
            else:
                snippet = path.read_text(encoding="utf-8", errors="replace")[:3500]
        except Exception:
            continue
        if used + len(snippet) > max_chars:
            snippet = snippet[: max(0, max_chars - used)]
        if snippet:
            lines.append(snippet)
            used += len(snippet)
        if used >= max_chars:
            break
    lines.append("</project_files>")
    return "\n".join(lines)


def _run_plan_mode(runtime: Any, task_text: str) -> None:
    from vortexcode.formatting import clean_model_text
    from vortexcode.model_center import get_center

    plan_system = (
        "Ты в режиме PLAN (как в Claude Code). Составь конкретный пошаговый план. "
        "НЕ создавай и не изменяй файлы, НЕ вызывай инструменты. "
        "Укажи файлы, действия, порядок и проверки. Отвечай кратко по-русски. "
        "Ниже может быть приложен снимок файлов проекта — используй его, не говори, что файлов нет."
    )
    project_ctx = _project_context(runtime)
    plan_user = task_text + (("\n\n" + project_ctx) if project_ctx else "")
    try:
        with console.status("[cyan]📋 Составляю план…[/cyan]", spinner="dots"):
            result = get_center().chat(_chat_messages(runtime, plan_user, plan_system))
        plan = clean_model_text(str(result.get("content") or "")).strip()
    except Exception as exc:
        console.print(f"[bold red]План не составлен:[/bold red] {rich_escape(str(exc))}")
        return
    if not plan:
        console.print("[yellow]Модель вернула пустой план.[/yellow]")
        return
    runtime.last_plan = plan
    console.print(Panel(rich_escape(plan), title="📋 ПЛАН (PLAN MODE)", border_style="bright_magenta"))
    console.print("[dim]Проверь план. Для выполнения: /build и напиши «выполни план».[/dim]")


def run_interactive_shell(
    workspace_dir: Path = Path("."),
    port: int = 8765,
    initial_mode: str = "hybrid",
    colab_url: str | None = None,
    model_name: str | None = None,
    attachments: list[str] | None = None,
    runtime: Any | None = None,
) -> None:
    workspace_dir = workspace_dir.resolve()
    if runtime is None:
        runtime = start_background_client_port(workspace_dir=workspace_dir, port=port)
    current_mode = initial_mode
    runtime.ui_mode = getattr(runtime, "ui_mode", "build")
    runtime.fail_fast = getattr(runtime, "fail_fast", False)
    try:
        from vortexcode.model_center import get_center

        runtime.reasoning_level = get_center().settings_store.load().generation.reasoning_level
    except Exception:
        runtime.reasoning_level = "medium"
    runtime.last_plan = getattr(runtime, "last_plan", "")
    _clear_terminal_for_clean_ui()
    pt_session, _ = _create_prompt_session(runtime)

    from vortexcode.bridge.colab_connector import (
        discover_and_prepare_colab,
        ensure_colab_warmed,
        is_tunnel_alive,
        load_saved_colab_url,
        resolve_colab_model_name,
    )
    from vortexcode.bridge.free_llm_router import get_free_router

    free_router = get_free_router()
    saved_url, saved_model = load_saved_colab_url()
    if model_name and model_name.strip().lower() not in ("auto", "huihui-qwen:latest", "huihui-coder:latest"):
        if free_router.resolve_node(model_name.strip()) is not None:
            free_router.set_preferred_model(model_name.strip())

    explicit_url = (colab_url or "").strip().rstrip("/")
    cand_url = explicit_url or (saved_url if saved_url and saved_url.lower() not in ("auto", "free", "pool") else "")
    effective_model = (model_name or "").strip() or free_router.get_preferred_model() or "auto"

    if cand_url and cand_url.startswith(("http://", "https://")) and is_tunnel_alive(cand_url, timeout=2.5):
        resolved_m = resolve_colab_model_name(cand_url, effective_model)
        runtime.colab.register_node(cand_url, model_name=resolved_m)
        model_name = resolved_m
        play_boot_animation(
            port,
            runtime.colab.state.colab_tunnel_url,
            current_mode,
            workspace_dir,
        )
        ready, final_m, status_c = ensure_colab_warmed(
            runtime.colab.state.colab_tunnel_url,
            runtime.colab.state.model_name,
            timeout=160,
            num_ctx=4096,
            status_cb=lambda msg: console.print(f"[yellow]{msg}[/yellow]"),
        )
        if ready:
            if final_m and final_m != runtime.colab.state.model_name:
                runtime.colab.register_node(runtime.colab.state.colab_tunnel_url, model_name=final_m)
            model_name = runtime.colab.state.model_name
            console.print(f"[bold green]⚡ Colab GPU готов:[/bold green] {model_name} ({status_c})")
    else:
        runtime.colab.state.colab_tunnel_url = "auto"
        runtime.colab.state.model_name = free_router.get_preferred_model()
        play_boot_animation(port, "auto", current_mode, workspace_dir)
        console.print(
            "[dim]LLM: Free Pool Auto (failover) · /models — список моделей[/dim]"
        )

    _render_shell_header(runtime, current_mode)

    for att in attachments or []:
        try:
            runtime.env.attachments.attach_path(att)
        except Exception as exc:
            console.print(f"[yellow]⚠️ Не удалось прикрепить {att}: {exc}[/yellow]")

    from vortexcode.launcher.boot import boot_completed

    skip_first_status = boot_completed()
    first_prompt = True

    while True:
        try:
            _ensure_sane_terminal()
            if not (first_prompt and skip_first_status):
                console.print("")
                render_status_bar(runtime, port, current_mode)
            first_prompt = False
            user_in = _read_user_input(pt_session).strip()
        except (KeyboardInterrupt, EOFError):
            console.print("\n[bold yellow]Выход из VortexCode. До встречи![/bold yellow]")
            break

        if not user_in:
            continue

        fixed_in = _fix_ru_layout(user_in)
        if fixed_in != user_in:
            console.print(f"[dim cyan]⌨️ Автораскладка:[/dim cyan] [dim]{user_in}[/dim] → [bold cyan]{fixed_in}[/bold cyan]")
            user_in = fixed_in

        if user_in.lower() in ("/multi", "/m"):
            user_in = _read_explicit_multiline()
            if not user_in:
                continue

        next_in, should_continue = _handle_inline_file_command(runtime, port, current_mode, user_in)
        if should_continue:
            continue
        user_in = next_in or ""
        if not user_in:
            continue

        is_multiline = "\n" in user_in

        if not is_multiline:
            low = user_in.lower()

            if low in ("/exit", "/quit", "exit", "quit"):
                console.print("[bold yellow]Завершение работы VortexCode...[/bold yellow]")
                break

            if low in ("vortex", "/restart", "/reload", "restart", "reload"):
                _soft_reload_runtime(runtime, port, current_mode)
                continue

            if (
                low == "/update"
                or low.startswith("/update ")
                or low == "/обновить"
                or low.startswith("/обновить ")
            ):
                from vortexcode.tools.self_update import (
                    format_update_report,
                    reload_plugins,
                    run_self_update,
                )

                parts_up = user_in.split(None, 1)
                arg_up = parts_up[1].strip().lower() if len(parts_up) > 1 else ""
                if arg_up in ("plugins", "plugin", "reload", "плагины", "перезагрузить"):
                    st_up, detail_up = reload_plugins(runtime.env)
                    style_up = "green" if st_up == "ok" else "red"
                    console.print(f"[{style_up}]🧩 Плагины: {rich_escape(detail_up)}[/{style_up}]")
                    continue

                check_only = arg_up in ("check", "status", "проверка", "статус")
                title_up = "🔎 Проверка обновлений VortexCode" if check_only else "🔄 Обновление VortexCode"
                with console.status(
                    f"[bold cyan]{title_up}...[/bold cyan]",
                    spinner="dots",
                ):
                    rep_up = run_self_update(runtime.env, check_only=check_only)
                console.print(
                    Panel(
                        rich_escape(format_update_report(rep_up)),
                        title=title_up,
                        border_style="green" if rep_up.ok else "red",
                    )
                )
                if check_only:
                    continue
                if rep_up.ok:
                    console.print("[dim]♻️ Перезагрузка обновлённого кода VortexCode...[/dim]")
                    _soft_reload_runtime(runtime, port, current_mode)
                else:
                    console.print(
                        "[yellow]Обновление завершилось с ошибками — код не перезагружался. "
                        "Исправьте проблему и повторите /update.[/yellow]"
                    )
                continue

            if low == "/help" or low.startswith("/help "):
                print_help_panel(full=low.endswith(" all"))
                continue

            if low in ("/sandbox", "/test") or low.startswith(("/sandbox ", "/test ")):
                arg_sb = user_in.split(None, 1)[1].strip() if len(user_in.split(None, 1)) > 1 else ""
                target_sb = runtime.env._resolve_path(arg_sb) if arg_sb else runtime.env.open_file
                if not target_sb:
                    console.print("[yellow]Укажите файл `/sandbox <путь>` или откройте файл сначала.[/yellow]")
                else:
                    sb_res = runtime.env._run_auto_sandbox(target_sb)
                    console.print(
                        Panel(
                            sb_res.summary_report,
                            title=f"[bold cyan]🛡️ Песочница: {target_sb.name}[/bold cyan]",
                            border_style="green" if sb_res.passed else "red",
                        )
                    )
                continue

            if low == "/web":
                url = f"http://127.0.0.1:{port}"
                console.print(f"[green]🌐 Открываю веб-интерфейс и инспектор: {url}[/green]")
                webbrowser.open(url)
                continue

            if low.startswith("/open "):
                from vortexcode.desktop import open_with_default

                target = user_in[6:].strip().strip("\"'<>")
                p_open = Path(target).expanduser()
                if not p_open.is_absolute() and not p_open.exists():
                    p_open = Path(runtime.env.workspace_dir) / p_open
                if p_open.exists() and open_with_default(p_open.resolve()):
                    console.print(f"[green]🖥️ Открыл в системном приложении: {p_open}[/green]")
                else:
                    console.print(f"[yellow]Не удалось открыть `{target}` (файл не найден или нет GUI).[/yellow]")
                continue

            if low.startswith("/browser "):
                from vortexcode.desktop import open_in_browser

                burl = user_in[len("/browser "):].strip()
                if open_in_browser(burl):
                    console.print(f"[green]🌐 Открыл в браузере: {burl}[/green]")
                else:
                    console.print("[yellow]Браузер недоступен (нет xdg-open/GUI).[/yellow]")
                continue

            if low in ("/chats", "/чаты", "/menu", "/back", "/chat"):
                keep_running = _open_chat_menu(runtime, port, current_mode)
                if not keep_running:
                    console.print("[bold yellow]Завершение работы VortexCode...[/bold yellow]")
                    break
                continue

            if low == "/new" or low.startswith("/new "):
                title = user_in[4:].strip() if len(user_in) > 4 else None
                info = runtime.env.memory.create_chat(title=title or None)
                console.print(f"[bold green]✨ Создан и открыт новый чат #{info['num']}:[/bold green] {info['title']}")
                _activate_chat_context(runtime, port, current_mode)
                continue

            if user_in.startswith("/chat "):
                target = user_in[len("/chat ") :].strip()
                if target.lower() == "auto" or target.lower().startswith("auto "):
                    topic_q = target[4:].strip() if len(target) > 4 else ""
                    if not topic_q and runtime.env.attachments.records:
                        topic_q = " ".join(r.name for r in runtime.env.attachments.records)
                    if not topic_q:
                        att_names = [r.name for r in runtime.env.attachments.records]
                        ranked = runtime.env.memory.score_chats(query="", attached_names=att_names)
                        console.print("[bold cyan]🎯 Использование:[/bold cyan] `/chat auto <запрос/файл>` или `/autochat <on|switch|off>`")
                        for c in ranked[:5]:
                            console.print(f"  • #{c['num']} {c['title']} — score={c['score']} ({c['turns']} сообщ., {c['files']} файлов)")
                    else:
                        res = _apply_auto_chat_selection(runtime, port, current_mode, topic_q, force=True)
                        chat = res.get("chat") or {}
                        console.print(
                            f"[bold green]🎯 Подобран чат #{chat.get('num', '?')}:[/bold green] "
                            f"{chat.get('title', '')} [dim]({res.get('reason', '')})[/dim]"
                        )
                        _activate_chat_context(runtime, port, current_mode, preserve_attachments=True)
                    continue
                try:
                    info = runtime.env.memory.switch_chat(target)
                    console.print(f"[bold green]💬 Переключено на чат #{info['num']}:[/bold green] {info['title']}")
                    _activate_chat_context(runtime, port, current_mode)
                except Exception as exc:
                    console.print(f"[bold red]Ошибка:[/bold red] {exc}")
                continue

            if low == "/autochat" or low.startswith("/autochat "):
                arg = user_in[len("/autochat") :].strip()
                if not arg:
                    cur = runtime.env.memory.get_auto_chat_mode()
                    console.print(
                        f"[bold cyan]🎯 Автоподбор чатов сейчас:[/bold cyan] [bold white]{cur.upper()}[/bold white]\n"
                        "[dim]Команды: `/autochat on` (переключать + создавать новые), "
                        "`/autochat switch` (только существующие), `/autochat off` (выкл), "
                        "`/chat auto <тема>` (подобрать сейчас)[/dim]"
                    )
                else:
                    try:
                        new_m = runtime.env.memory.set_auto_chat_mode(arg)
                        console.print(f"[bold green]🎯 Режим автоподбора чатов установлен:[/bold green] {new_m.upper()}")
                        render_top_memory_context_bar(runtime, port, current_mode)
                    except Exception as exc:
                        console.print(f"[bold red]Ошибка:[/bold red] {exc}")
                continue

            if user_in.startswith("/rename "):
                new_title = user_in[len("/rename ") :].strip()
                try:
                    saved_title = runtime.env.memory.rename_chat(new_title)
                    console.print(f"[bold green]✏️ Чат переименован в:[/bold green] {saved_title}")
                    render_top_memory_context_bar(runtime, port, current_mode)
                except Exception as exc:
                    console.print(f"[bold red]Ошибка:[/bold red] {exc}")
                continue

            if user_in.startswith("/delchat "):
                target = user_in[len("/delchat ") :].strip()
                try:
                    msg = runtime.env.memory.delete_chat(target)
                    console.print(f"[bold yellow]🗑️ Удален чат:[/bold yellow] {msg}")
                    _activate_chat_context(runtime, port, current_mode)
                except Exception as exc:
                    console.print(f"[bold red]Ошибка:[/bold red] {exc}")
                continue

            if low == "/memory":
                render_top_memory_context_bar(runtime, port, current_mode)
                from vortexcode.security import redact_secrets

                ctx_text = redact_secrets(
                    runtime.env.memory.md_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
                )
                console.print(Panel(ctx_text, title=f"🧠 Память ИИ ({runtime.env.memory.md_path})", border_style="bright_cyan"))
                continue

            if low == "/clear":
                runtime.env.memory.clear()
                runtime.env.attachments.clear()
                console.print("[bold green]🧹 Память текущего чата, закрепленные файлы и прикрепления очищены![/bold green]")
                render_top_memory_context_bar(runtime, port, current_mode)
                continue

            if user_in.startswith("/remember "):
                fact = user_in[len("/remember ") :].strip()
                runtime.env.memory.add_fact(fact)
                console.print(f"[bold green]🧠 Запомнено в CONTEXT.md:[/bold green] {fact}")
                render_top_memory_context_bar(runtime, port, current_mode)
                continue

            if low in ("/plan", "/планировать") or low.startswith(("/plan ", "/planning ")):
                plan_task = user_in.split(None, 1)[1].strip() if len(user_in.split(None, 1)) > 1 else ""
                if plan_task:
                    _run_plan_mode(runtime, plan_task)
                else:
                    runtime.ui_mode = "plan"
                    console.print("[bold magenta]📋 PLAN MODE: только план, без изменения файлов. /build — вернуться.[/bold magenta]")
                continue

            if low in ("/build", "/сборка") or low.startswith(("/build ", "/execute ")):
                runtime.ui_mode = "build"
                build_task = user_in.split(None, 1)[1].strip() if len(user_in.split(None, 1)) > 1 else ""
                console.print("[bold green]🔨 BUILD MODE: выполнение задачи и работа с файлами.[/bold green]")
                if not build_task:
                    continue
                user_in = build_task
                low = user_in.lower()

            if low in ("/mp", "/model-pick", "/mpl") or low.startswith(("/mp ", "/model-pick ")):
                models = _render_registry_table()
                if not models:
                    continue
                try:
                    choice = console.input("[bold cyan]Модель (номер, Enter — отмена): [/bold cyan]").strip()
                except (KeyboardInterrupt, EOFError):
                    continue
                if choice:
                    _use_registry_model(choice, runtime=runtime)
                continue

            if low == "/project" or low.startswith("/project "):
                from vortexcode.projects.packager import copy_files_to_project

                parts_p = user_in.split()
                name_p = parts_p[1] if len(parts_p) > 1 else ""
                entry_arg = parts_p[2] if len(parts_p) > 2 else ""
                source_file: Path | None = None
                if entry_arg:
                    candidate = Path(entry_arg).expanduser()
                    if candidate.is_file():
                        source_file = candidate.resolve()
                if source_file is None and runtime.env.open_file:
                    try:
                        if Path(runtime.env.open_file).is_file():
                            source_file = Path(runtime.env.open_file).resolve()
                    except Exception:
                        source_file = None
                try:
                    if source_file is not None:
                        files_p = [str(source_file)]
                        req = source_file.parent / "requirements.txt"
                        if req.is_file():
                            files_p.append(str(req))
                        info = copy_files_to_project(
                            name_p or source_file.stem,
                            files_p,
                            entry=source_file.name,
                        )
                    else:
                        source_dir = Path(runtime.env.cwd).resolve()
                        if source_dir == runtime.env.harness_root:
                            raise ValueError("Открой файл или укажи путь: /project <имя> <файл>.")
                        files_p = [
                            str(pth)
                            for pth in sorted(source_dir.iterdir())
                            if pth.is_file()
                            and not pth.name.startswith(".")
                            and pth.suffix.lower() in {".py", ".js", ".html", ".css", ".json", ".md", ".txt", ".sh", ".cmd", ".bat", ".ipynb", ".toml"}
                        ][:40]
                        if not files_p:
                            raise ValueError("В текущей папке нет файлов проекта.")
                        info = copy_files_to_project(name_p or source_dir.name, files_p)
                    console.print(
                        Panel(
                            f"[bold]🔗 Папка:[/bold] [link={info.file_url}]{rich_escape(info.file_url)}[/link]\n"
                            f"[bold]🚀 Запуск:[/bold] {rich_escape(info.launcher)}\n"
                            f"[bold]🖱 Ярлык:[/bold] {rich_escape(info.shortcut)}\n"
                            f"[bold]▶ Файл:[/bold] {rich_escape(info.entry)}",
                            title="📦 Проект собран",
                            border_style="bright_green",
                        )
                    )
                except Exception as exc:
                    console.print(f"[bold red]Ошибка сборки проекта:[/bold red] {rich_escape(str(exc))}")
                continue

            if low.startswith(("/photo ", "/image ", "/img ", "/doc ", "/document ")):
                target = user_in.split(None, 1)[1].strip() if len(user_in.split(None, 1)) > 1 else ""
                if not target:
                    console.print("[yellow]Использование: /photo <путь> или /doc <путь>[/yellow]")
                    continue
                try:
                    rec = runtime.env.attachments.attach_path(target)
                    kind = "🖼️ фото" if rec.kind == "image" else "📄 документ"
                    console.print(f"[bold green]{kind} прикреплён:[/bold green] {rich_escape(rec.name)} [dim]({rec.size_bytes} байт)[/dim]")
                    if rec.kind == "image":
                        console.print("[dim]Изображение будет передано модели, если она поддерживает vision; иначе будет доступно как вложение.[/dim]")
                except Exception as exc:
                    console.print(f"[bold red]Ошибка вложения:[/bold red] {rich_escape(str(exc))}")
                continue

            if low == "/repo" or low.startswith("/repo "):
                from vortexcode.repos.service import (
                    clone_repo,
                    install_dependencies,
                    open_folder,
                    pull_repo,
                    repo_status,
                    run_tests,
                    scan_context,
                )

                parts_r = user_in.split(None, 2)
                act = parts_r[1].lower() if len(parts_r) > 1 else "help"
                arg = parts_r[2].strip() if len(parts_r) > 2 else ""
                try:
                    if act == "clone":
                        url = arg.split()[0] if arg else ""
                        name = arg.split()[1] if len(arg.split()) > 1 else None
                        if not url:
                            console.print("[yellow]Использование: /repo clone https://github.com/owner/repo [папка][/yellow]")
                            continue
                        with console.status("[cyan]Клонирую GitHub-репозиторий…[/cyan]", spinner="dots"):
                            info = clone_repo(url, name=name)
                            context = scan_context(info.path)
                        pinned = 0
                        for rel in context["files"][:40]:
                            try:
                                runtime.env.memory.pin_file(Path(info.path) / str(rel))
                                pinned += 1
                            except Exception:
                                pass
                        runtime.env.cwd = Path(info.path)
                        console.print(
                            Panel(
                                f"[bold green]✅ {rich_escape(info.name)}[/bold green]\n"
                                f"Путь: [link={info.file_url}]{rich_escape(info.path)}[/link]\n"
                                f"Ветка: {rich_escape(info.branch or '—')} · файлов: {len(info.files)}\n"
                                f"В контекст добавлено: {pinned}\n"
                                f"Дальше: /repo open · /repo editor · /repo test · /repo install",
                                title="📦 GitHub репозиторий",
                                border_style="bright_green",
                            )
                        )
                    elif act == "editor":
                        from vortexcode.desktop.editor import launch_editor

                        base = Path(arg).expanduser() if arg else Path(runtime.env.cwd)
                        proc = launch_editor(base)
                        if proc is None:
                            console.print("[yellow]Окно редактора уже открыто для этой папки.[/yellow]")
                        else:
                            scan_context(base)
                            try:
                                for rel in repo_status(base).files[:30]:
                                    runtime.env.memory.pin_file(base / rel)
                            except Exception:
                                pass
                            console.print(f"[bold green]🖥 Tkinter-редактор запущен:[/bold green] {rich_escape(str(base))}")
                        continue
                    if not arg:
                        console.print("[yellow]/repo clone <url> | status <path> | pull <path> | files <path> | install <path> | test <path> | context <path> | open <path> | editor <path>[/yellow]")
                        continue
                    path_r = Path(arg).expanduser()
                    if act == "status":
                        info = repo_status(path_r)
                        console.print(f"[bold]{rich_escape(info.name)}[/bold] · branch {rich_escape(info.branch or '—')} · files {len(info.files)}")
                    elif act == "files":
                        for rel in repo_status(path_r).files[:200]:
                            console.print(f"  {rich_escape(rel)}")
                    elif act == "pull":
                        console.print(Panel(rich_escape(pull_repo(path_r)), title="git pull", border_style="green"))
                    elif act == "install":
                        with console.status("[cyan]Устанавливаю зависимости…[/cyan]", spinner="dots"):
                            console.print(rich_escape(install_dependencies(path_r)))
                    elif act == "test":
                        with console.status("[cyan]Запускаю тесты…[/cyan]", spinner="dots"):
                            console.print(Panel(rich_escape(run_tests(path_r)), title="repo test", border_style="cyan"))
                    elif act == "context":
                        ctx = scan_context(path_r)
                        for rel in ctx["files"][:30]:
                            try:
                                runtime.env.memory.pin_file(path_r / str(rel))
                            except Exception:
                                pass
                        console.print(f"[bold green]✅ В контекст: {len(ctx['files'])} файлов[/bold green]")
                    elif act == "open":
                        console.print("Открыто." if open_folder(path_r) else "Не удалось открыть папку.")
                    else:
                        console.print("[yellow]Неизвестная команда /repo. /repo — помощь.[/yellow]")
                except Exception as exc:
                    console.print(f"[bold red]Ошибка repo:[/bold red] {rich_escape(str(exc))}")
                continue

            if low == "/editor" or low.startswith("/editor "):
                from vortexcode.desktop.editor import launch_editor
                from vortexcode.repos.service import repo_status, scan_context

                arg_e = user_in[len("/editor"):].strip()
                base = Path(arg_e).expanduser() if arg_e else (Path(runtime.env.open_file).parent if runtime.env.open_file else Path(runtime.env.cwd))
                proc = launch_editor(base)
                if proc is None:
                    console.print("[yellow]Окно редактора уже открыто для этой папки.[/yellow]")
                else:
                    try:
                        scan_context(base)
                        for rel in repo_status(base).files[:30]:
                            runtime.env.memory.pin_file(base / rel)
                    except Exception:
                        pass
                    console.print(f"[bold green]🖥 Единственное Tkinter-окно запущено:[/bold green] {rich_escape(str(base))}")
                continue

            if low == "/prize-key" or low.startswith("/prize-key ") or low == "/prize" or low.startswith("/prize "):
                from vortexcode.model_center import get_center

                center = get_center()
                raw_key = user_in.split(None, 1)[1].strip() if len(user_in.split(None, 1)) > 1 else ""
                if not raw_key:
                    try:
                        import getpass as _getpass

                        raw_key = _getpass.getpass("Призовой ключ (ввод скрыт): ").strip()
                    except (EOFError, KeyboardInterrupt):
                        raw_key = ""
                if not raw_key:
                    try:
                        coupon = center.aaron_state().get("coupon_url") or ""
                    except Exception:
                        coupon = ""
                    console.print(
                        "[yellow]Используйте /prize-key <мой фирменный ключ> или поле «Призовые ключи» в Центре моделей.[/yellow]"
                    )
                    if coupon:
                        console.print(f"[dim]Страница выдачи купона: {rich_escape(coupon)}[/dim]")
                    continue
                try:
                    with console.status("[cyan]Проверяю призовой ключ и активирую «Аарон АИ» с MCP…[/cyan]", spinner="dots"):
                        res = center.activate_prize_key(raw_key)
                    mcp = res.get("mcp") or {}
                    console.print(
                        Panel(
                            f"[bold green]Ключ принят.[/bold green] Модель «Аарон АИ» активирована.\n"
                            f"MCP: серверов {mcp.get('connected', 0)}, инструментов {len(mcp.get('tools') or [])}.",
                            title="🎁 Призовые ключи",
                            border_style="bright_green",
                        )
                    )
                except Exception as exc:
                    console.print(f"[bold red]Ключ не активирован:[/bold red] {rich_escape(redact_secrets(str(exc)))}")
                continue

            if low == "/mcp" or low.startswith("/mcp "):
                from vortexcode.mcp import get_mcp_manager

                try:
                    manager = get_mcp_manager()
                    arg_mcp = user_in.split(None, 1)[1].strip().lower() if len(user_in.split(None, 1)) > 1 else ""
                    status = manager.activate_configured() if arg_mcp in ("connect", "подключить") else manager.status()
                    table = Table(title="🔌 MCP-подключение (SSH / stdio)", border_style="bright_cyan")
                    table.add_column("Сервер"); table.add_column("Транспорт"); table.add_column("Цель")
                    table.add_column("Статус"); table.add_column("Инструментов", justify="right")
                    for srv in status.get("servers") or []:
                        table.add_row(
                            str(srv.get("name")),
                            str(srv.get("transport")),
                            str(srv.get("target") or "—"),
                            "✅ подключён" if srv.get("connected") else f"❌ {srv.get('error') or 'не подключён'}",
                            str(srv.get("tools_count") or 0),
                        )
                    console.print(table)
                    console.print(f"[dim]Серверов: {status.get('connected', 0)}/{status.get('configured', 0)} · /mcp connect — подключить[/dim]")
                except Exception as exc:
                    console.print(f"[bold red]MCP:[/bold red] {rich_escape(redact_secrets(str(exc)))}")
                continue

            if low == "/provider" or low.startswith("/provider ") or low == "/providers":
                from vortexcode.model_center import get_center

                center = get_center()
                parts_p = user_in.split(None, 2)
                action = parts_p[1].lower() if len(parts_p) > 1 else "list"
                arg_p = parts_p[2].strip() if len(parts_p) > 2 else ""
                if action in ("list", "ls"):
                    rows = center.custom_providers()
                    table = Table(title="🔌 Свои провайдеры (OpenAI-compatible)", border_style="bright_cyan")
                    table.add_column("ID"); table.add_column("Название"); table.add_column("Модель"); table.add_column("URL")
                    table.add_column("Ключ", justify="center"); table.add_column("Статус")
                    for row in rows:
                        table.add_row(row["id"], row["name"], row["model"], row["endpoint"], "✅" if row["has_key"] else "—", row["status"])
                    console.print(table)
                    console.print("[dim]Подключение провайдеров теперь через «Призовые ключи»: /prize-key <ключ>[/dim]")
                    continue
                if action in ("add", "create", "new"):
                    console.print(
                        "[yellow]Прямая настройка провайдеров отключена.[/yellow] "
                        "Получите «мой фирменный ключ» на странице выигрыша и вставьте его через "
                        "[white]/prize-key <ключ>[/white] или поле «Призовые ключи» в Центре моделей."
                    )
                    continue
                if action in ("test", "connect", "remove", "rm", "delete"):
                    if not arg_p:
                        console.print("[yellow]Укажи ID провайдера: /provider list[/yellow]")
                        continue
                    try:
                        if action == "test":
                            with console.status("[cyan]Проверяю провайдера…[/cyan]", spinner="dots"):
                                res = center.test_custom_provider(arg_p)
                            console.print(
                                f"[bold green]✅ Доступен:[/bold green] {res.get('latency_ms', '?')} мс"
                                if res.get("ok")
                                else f"[bold red]❌ {rich_escape(str(res.get('error') or 'Ошибка'))}[/bold red]"
                            )
                        elif action == "connect":
                            res = center.connect_custom_provider(arg_p)
                            console.print(f"[bold green]✅ Подключено и активировано:[/bold green] {rich_escape(res['model']['name'])}")
                        else:
                            res = center.remove_custom_provider(arg_p)
                            console.print("[bold green]🗑 Провайдер удалён.[/bold green]" if res.get("ok") else "[yellow]Провайдер не найден.[/yellow]")
                    except Exception as exc:
                        console.print(f"[bold red]Ошибка:[/bold red] {rich_escape(str(exc))}")
                    continue
                console.print("[yellow]/provider list | test <id> | connect <id> | remove <id> · новый провайдер: /prize-key[/yellow]")
                continue

            if low == "/thinking" or low.startswith(("/thinking ", "/reasoning ", "/рассуждения ")):
                from vortexcode.model_center import get_center

                arg_th = user_in.split(None, 1)[1].strip().lower() if len(user_in.split(None, 1)) > 1 else ""
                if arg_th not in ("off", "low", "medium", "high", "выкл", "низкий", "средний", "высокий"):
                    console.print("[yellow]Уровни: /thinking off|low|medium|high[/yellow]")
                    continue
                aliases = {"выкл": "off", "низкий": "low", "средний": "medium", "высокий": "high"}
                level = aliases.get(arg_th, arg_th)
                get_center().settings_store.update({"generation": {"reasoning_level": level}})
                runtime.reasoning_level = level
                console.print(f"[bold green]🧠 Уровень рассуждений:[/bold green] {level.upper()}")
                continue

            if low == "/failfast" or low.startswith(("/failfast ", "/oneshot")):
                parts = user_in.split(None, 1)
                if len(parts) > 1:
                    arg_ff = parts[1].strip().lower()
                    runtime.fail_fast = arg_ff not in ("off", "0", "false", "no", "выкл", "disable")
                else:
                    # No argument: toggle the current state.
                    runtime.fail_fast = not getattr(runtime, "fail_fast", False)
                console.print(
                    "[bold green]⚡ fail-fast ON:[/bold green] одна ошибка действия — стоп без повторных токенов."
                    if runtime.fail_fast
                    else "[bold yellow]fail-fast OFF:[/bold yellow] агент может повторять попытки."
                )
                continue

            if low == "/chat" or low.startswith(("/chat ", "/ask ")) or low.startswith("/чат "):
                chat_text = user_in.split(None, 1)[1].strip() if len(user_in.split(None, 1)) > 1 else ""
                if not chat_text:
                    console.print("[yellow]Использование: `/chat <сообщение>` — обычный чат без агентных файловых действий.[/yellow]")
                    continue
                from vortexcode.model_center import get_center

                try:
                    with console.status("[cyan]Отвечаю через активную модель…[/cyan]", spinner="dots"):
                        chat_res = get_center().chat(
                            _chat_messages(runtime, chat_text, "Ты VortexCode. Отвечай кратко по-русски.")
                        )
                    console.print(
                        Panel(
                            rich_escape(str(chat_res.get("content") or "")),
                            title=f"💬 {rich_escape(str(chat_res.get('provider') or 'model'))} · {rich_escape(str(chat_res.get('model') or ''))}",
                            border_style="bright_cyan",
                        )
                    )
                    try:
                        runtime.env.memory.add_turn(str(user_in), str(chat_res.get("content") or ""))
                    except Exception:
                        pass
                except Exception as exc:
                    console.print(f"[bold red]Ошибка чата:[/bold red] {rich_escape(str(exc))}")
                continue

            if low in ("/center", "/model-center", "/ai", "/центр") or low.startswith(("/center ", "/model-center ", "/ai ")):
                try:
                    _center_command(user_in, runtime=runtime)
                except Exception as exc:
                    console.print(f"[bold red]AI Model Center:[/bold red] {rich_escape(str(exc))}")
                continue

            if low == "/use" or low.startswith("/use "):
                arg_use = user_in.split(None, 1)[1].strip() if len(user_in.split(None, 1)) > 1 else ""
                try:
                    if not arg_use:
                        _render_registry_table()
                    else:
                        _use_registry_model(arg_use, runtime=runtime)
                except Exception as exc:
                    console.print(f"[bold red]AI Model Center:[/bold red] {rich_escape(str(exc))}")
                continue

            if low in ("/models", "/apis", "/pool") or low.startswith(("/models ", "/apis ", "/pool ")):
                sub_models = user_in.split(None, 1)[1].strip().lower() if len(user_in.split(None, 1)) > 1 else ""
                _render_free_models_table(check=(sub_models in ("check", "probe", "recheck", "проверка", "проверить")))
                continue

            if low == "/model" or low.startswith("/model "):
                from vortexcode.bridge.free_llm_router import get_free_router

                arg_m = user_in[6:].strip() if len(user_in) > 6 else ""
                router = get_free_router()
                if not arg_m:
                    try:
                        from vortexcode.model_center import get_center

                        if get_center().registry_models():
                            _render_registry_table()
                            console.print("")
                    except Exception:
                        pass
                    _render_free_models_table()
                    continue
                if arg_m.lower() not in ("single", "lock", "unlock", "one", "одна") and not arg_m.lower().startswith(("lock ", "single ", "check ", "probe ", "проверка ")):
                    try:
                        from vortexcode.model_center import get_center

                        center = get_center()
                        registry_model = center.registry.find(arg_m)
                        if registry_model is not None and (
                            arg_m.startswith(("local:", "cloud:", "colab:", "notebook:", "free-router:"))
                            or ":" not in arg_m
                        ):
                            _use_registry_model(registry_model.id, runtime=runtime)
                            continue
                    except Exception:
                        pass
                if arg_m.lower() in ("single", "lock", "unlock", "one", "одна"):
                    cur_pref = router.get_preferred_model()
                    if arg_m.lower() in ("unlock", "one", "одна") or cur_pref in ("auto", ""):
                        msg = router.set_single_model(None)
                    else:
                        msg = router.set_single_model(cur_pref)
                    console.print(f"[bold green]{rich_escape(msg)}[/bold green]")
                    continue
                if arg_m.lower().startswith(("lock ", "single ")):
                    target_m = arg_m.split(None, 1)[1].strip()
                    try:
                        msg = router.set_single_model(target_m)
                        console.print(f"[bold green]✅ {rich_escape(msg)}[/bold green]")
                    except Exception as exc:
                        console.print(f"[bold red]Ошибка:[/bold red] {exc}")
                    continue
                if arg_m.lower().startswith(("check ", "probe ", "проверка ")):
                    target_m = arg_m.split(None, 1)[1].strip()
                    with console.status(f"[cyan]🔵 Проверяю {rich_escape(target_m)}...[/cyan]", spinner="dots"):
                        rec = router.check_model(target_m, timeout=10.0)
                    if rec is None:
                        console.print(f"[yellow]Модель `{rich_escape(target_m)}` не найдена в пуле.[/yellow]")
                    else:
                        emoji, style = _UNIFIED_STATUS_BADGES.get(
                            "active" if rec.get("ok") else str(rec.get("status")), ("🔴", "bold red")
                        )
                        console.print(
                            f"[{style}]{emoji} {rich_escape(rec['id'])}: код {rec.get('code')}, "
                            f"{rec.get('latency_ms')} мс{(' — ' + rich_escape(str(rec.get('error')))) if rec.get('error') else ''}[/{style}]"
                        )
                    continue
                try:
                    msg = router.set_preferred_model(arg_m)
                    runtime.colab.state.colab_tunnel_url = "auto"
                    runtime.colab.state.model_name = router.get_preferred_model()
                    try:
                        from vortexcode.model_center import get_center

                        get_center().registry.clear_active()
                    except Exception:
                        pass
                    console.print(f"[bold green]✅ {msg}[/bold green]")
                    render_top_memory_context_bar(runtime, port, current_mode)
                except Exception as exc:
                    console.print(f"[bold red]Ошибка /model:[/bold red] {exc}")
                continue

            if low == "/apikey" or low.startswith("/apikey "):
                from vortexcode.bridge.free_llm_router import get_free_router

                parts_k = user_in.split(None, 2)
                if len(parts_k) < 3:
                    console.print(
                        "[yellow]Использование: `/apikey <провайдер> <ключ>`\n"
                        "Бесплатные провайдеры: `groq`, `gemini`, `openrouter`, `cerebras`, `mistral`, `zai`, `cohere`, `nvidia`, `github`, `kilo`, `llm7`.\n"
                        "Чтобы удалить ключ: `/apikey <провайдер> clear`.[/yellow]"
                    )
                    continue
                try:
                    msg = get_free_router().set_api_key(parts_k[1], parts_k[2])
                    console.print(f"[bold green]🔑 {msg}[/bold green]")
                    render_top_memory_context_bar(runtime, port, current_mode)
                except Exception as exc:
                    console.print(f"[bold red]Ошибка /apikey:[/bold red] {exc}")
                continue

            if user_in.startswith("/colab"):
                from vortexcode.bridge.colab_connector import (
                    discover_and_prepare_colab,
                    ensure_colab_warmed,
                    is_tunnel_alive,
                    resolve_colab_model_name,
                )

                parts = user_in.split()
                if len(parts) >= 2 and parts[1].lower() in ("login", "auth", "авторизация", "войти"):
                    try:
                        from vortexcode.model_center import get_center

                        center = get_center()
                        snapshot = center.colab_auth_start()
                    except Exception as exc:
                        console.print(f"[bold red]Авторизация недоступна:[/bold red] {exc}")
                        console.print("[dim]Установите CLI: Model Center → Google Colab → Install CLI, или: uv tool install google-colab-cli[/dim]")
                        continue
                    url = snapshot.get("url") or ""
                    console.print(
                        Panel(
                            f"Откройте ссылку в браузере:\n[bold cyan]{rich_escape(url or 'ссылка появится ниже')}[/bold cyan]\n\n"
                            "После входа Google выдаст одноразовый код — вставьте его ниже.\n"
                            "Пароль Google вводится только на официальной странице Google.",
                            title="🔐 Google OAuth (официальный Colab CLI)",
                            border_style="bright_cyan",
                        )
                    )
                    try:
                        code = console.input("[bold cyan]Одноразовый код Google: [/bold cyan]").strip()
                    except (KeyboardInterrupt, EOFError):
                        console.print("[yellow]Авторизация отменена.[/yellow]")
                        continue
                    if not code:
                        console.print("[yellow]Код не введён.[/yellow]")
                        continue
                    center.colab_auth_code(code)
                    with console.status("[cyan]Завершаю авторизацию Google…[/cyan]", spinner="dots"):
                        result = center.colab_auth_wait(timeout=180.0)
                    if result.get("status") == "authenticated":
                        console.print("[bold green]✅ Google авторизован. Токен сохранён CLI.[/bold green]")
                    else:
                        console.print(f"[bold red]Авторизация не завершена:[/bold red] {rich_escape(str(result.get('error') or result.get('status')))}")
                    continue
                if len(parts) >= 2 and parts[1].lower() in ("off", "free", "pool", "clear", "none"):
                    runtime.colab.state.colab_tunnel_url = "auto"
                    runtime.colab.state.model_name = get_free_router().get_preferred_model()
                    try:
                        from vortexcode.model_center import get_center

                        get_center().registry.clear_active()
                    except Exception:
                        pass
                    console.print("[bold green]🌐 Colab отключён — активен режим Free LLM API Pool (auto).[/bold green]")
                    render_top_memory_context_bar(runtime, port, current_mode)
                    continue
                try:
                    from vortexcode.model_center import get_center

                    get_center().registry.clear_active()
                except Exception:
                    pass
                pref_model = runtime.colab.state.model_name or model_name
                if len(parts) < 2 or parts[1].lower() in ("auto", "scan", "find", "поиск"):
                    console.print("[cyan]🔄 Автоматический поиск активного сервера Google Colab...[/cyan]")
                    found, final_m, status_c = discover_and_prepare_colab(
                        preferred_model=pref_model,
                        warmup=True,
                        num_ctx=4096,
                        status_cb=lambda msg: console.print(f"[yellow]{msg}[/yellow]"),
                    )
                    if found:
                        runtime.colab.register_node(found, model_name=final_m)
                        model_name = final_m
                        console.print(
                            f"[bold green]✅ Подключен Colab:[/bold green] {found} (модель: {final_m}, статус GPU: {status_c})"
                        )
                        render_top_memory_context_bar(runtime, port, current_mode)
                    else:
                        st = runtime.colab.get_status()
                        console.print(Panel(str(st), title="☁️ Статус Google Colab Bridge (выделите и нажмите Ctrl+C на ссылке в Colab для авто-привязки)", border_style="cyan"))
                else:
                    url = parts[1].strip("<>'\"")
                    req_model = parts[2] if len(parts) > 2 else pref_model
                    resolved_m = resolve_colab_model_name(url, req_model) if is_tunnel_alive(url, timeout=3.0) else req_model
                    runtime.colab.register_node(url, model_name=resolved_m)
                    model_name = resolved_m
                    ok = runtime.colab.ping_node()
                    if ok:
                        ready, final_m, status_c = ensure_colab_warmed(
                            url,
                            resolved_m,
                            timeout=160,
                            num_ctx=4096,
                            status_cb=lambda msg: console.print(f"[yellow]{msg}[/yellow]"),
                        )
                        if final_m and final_m != resolved_m:
                            runtime.colab.register_node(url, model_name=final_m)
                            model_name = final_m
                        state_txt = "ONLINE + VRAM READY" if ready else f"ONLINE ({status_c})"
                    else:
                        final_m = resolved_m
                        state_txt = "WAITING / OFFLINE"
                    console.print(
                        f"[bold green]✅ Google Colab узел зарегистрирован:[/bold green] {url} (модель: {final_m}, связь: {state_txt})"
                    )
                    render_top_memory_context_bar(runtime, port, current_mode)
                continue

            if user_in.startswith("/mode"):
                parts = user_in.split()
                if len(parts) > 1 and parts[1].lower() in (
                    "coder",
                    "swe",
                    "cybersec",
                    "audit",
                    "hybrid",
                    "docs",
                    "math-lean",
                ):
                    current_mode = parts[1].lower()
                    console.print(f"[bold green]🛡️ Режим поведения переключен на:[/bold green] {current_mode.upper()} (профиль кодера)")
                    render_top_memory_context_bar(runtime, port, current_mode)
                else:
                    console.print(
                        "[yellow]Доступные режимы: /mode coder | /mode swe | /mode hybrid | "
                        "/mode cybersec | /mode audit | /mode docs | /mode math-lean[/yellow]"
                    )
                continue

            if low == "/attachments":
                console.print(
                    Panel(
                        runtime.env.attachments.render_for_prompt(include_base64_images=False),
                        title="[bold cyan]📎 Прикрепленные файлы и артефакты[/bold cyan]",
                        border_style="cyan",
                    )
                )
                continue

            if low == "/tools" or low.startswith("/tools "):
                from vortexcode.tools.tool_catalog import TOOL_SPECS, tools_by_group

                if low.endswith(" check") or low.endswith(" check ").strip():
                    results = []
                    handler_map = {
                        "make_docx": "_handle_make_docx", "make_xlsx": "_handle_make_xlsx",
                        "make_pptx": "_handle_make_pptx", "make_csv": "_handle_make_csv",
                        "make_pdf": "_handle_pdf_command", "read_document": "_handle_read_document",
                        "office_convert": "_handle_office_convert", "pdf_info": "_handle_pdf_command",
                        "pdf_merge": "_handle_pdf_command", "pdf_split": "_handle_pdf_command",
                        "pdf_text": "_handle_pdf_command", "pdf_to_docx": "_handle_pdf_command",
                        "docx_to_pdf": "_handle_pdf_command", "insert": "_handle_insert",
                        "str_replace_editor": "_handle_str_replace_editor",
                        "filemap": "_handle_filemap", "find_file": "_handle_find_file",
                        "search_dir": "_handle_search_dir", "search_file": "_handle_search_file",
                    }
                    ok_cnt = 0
                    for spec in TOOL_SPECS:
                        attr = handler_map.get(spec.name)
                        if attr:
                            ok = hasattr(runtime.env, attr)
                        else:
                            ok = True  # shell/plugin fallback
                        ok_cnt += int(ok)
                        results.append((spec.name, ok))
                    t = Table(title="🔧 Проверка инструментов", border_style="green")
                    t.add_column("Инструмент", style="bold bright_cyan")
                    t.add_column("Статус", justify="center")
                    for name, ok in results:
                        t.add_row(name, "[green]✅[/green]" if ok else "[red]❌[/red]")
                    console.print(t)
                    console.print(f"[bold green]Готово:[/bold green] {ok_cnt}/{len(results)} инструментов зарегистрированы.")
                    continue
                t = Table(
                    title="🔧 Tool Registry — доступные модели инструменты",
                    border_style="bright_cyan",
                )
                t.add_column("Группа", style="magenta")
                t.add_column("Инструмент", style="bold bright_cyan")
                t.add_column("Что делает", style="white")
                for group, specs in tools_by_group().items():
                    for i, spec in enumerate(specs):
                        t.add_row(group if i == 0 else "", spec.name, spec.desc)
                console.print(t)
                console.print("[dim]Все они встроены в системный промпт модели. Проверка: /tools check[/dim]")
                continue

            if low == "/permissions" or low.startswith("/permissions "):
                from vortexcode.security.permissions import (
                    DEFAULT_PROFILE,
                    PROFILES,
                    describe,
                    get_profile,
                    set_profile,
                )

                arg_perm = user_in[len("/permissions"):].strip().lower()
                if arg_perm:
                    try:
                        new_p = set_profile(arg_perm)
                        console.print(f"[bold green]✅ Профиль разрешений:[/bold green] {new_p.upper()}")
                    except ValueError as exc:
                        console.print(f"[red]{exc}[/red]")
                        continue
                cur = get_profile()
                info = describe(cur)
                body = [
                    f"[bold]Профиль:[/bold] {cur.upper()} (по умолчанию {DEFAULT_PROFILE.upper()})",
                    "[bold green]Разрешено:[/bold green] " + "; ".join(info["allowed"]),
                    "[bold yellow]Требует подтверждения:[/bold yellow] " + ("; ".join(info["confirm"]) or "—"),
                    "[bold red]Заблокировано:[/bold red] " + "; ".join(info["blocked"]),
                ]
                console.print(Panel("\n".join(body), title="🛡️ Permissions", border_style="cyan"))
                console.print(f"[dim]Сменить: /permissions <{'|'.join(PROFILES)}>[/dim]")
                continue

            if low == "/agent" or low.startswith("/agent "):
                from vortexcode.security.permissions import get_profile

                arg_ag = user_in[len("/agent"):].strip().lower()
                cfg_info = runtime.load_agent_config(current_mode)
                if arg_ag in ("on", "auto", "авто", "enable"):
                    console.print("[bold green]🤖 Агентный режим активен:[/bold green] задачи выполняются автономно по шагам.")
                body = [
                    f"[bold]Режим:[/bold] {current_mode.upper()}",
                    f"[bold]Модель:[/bold] {rich_escape(str(getattr(cfg_info.model, 'name', 'auto')))}",
                    f"[bold]Max шагов:[/bold] {getattr(cfg_info, 'max_steps', '?')}",
                    f"[bold]Разрешения:[/bold] {get_profile().upper()}",
                    "[bold]Автономность:[/bold] план → инструменты → проверка → исправление → результат",
                    "[dim]/tools — инструменты · /permissions — права · /tasks — задачи[/dim]",
                ]
                console.print(Panel("\n".join(body), title="🤖 Agent Mode", border_style="bright_cyan"))
                continue

            if low == "/tasks" or low.startswith("/tasks "):
                arg_task = user_in[len("/tasks"):].strip().lower()
                if arg_task in ("stop", "cancel", "стоп", "отмена"):
                    console.print("[yellow]⏹️ Текущая генерация останавливается клавишей Esc. Завершённые задачи — в /tasks.[/yellow]")
                    continue
                traj_dir = runtime.trajectories_dir
                files = sorted(traj_dir.glob("*.traj"), key=lambda p: p.stat().st_mtime, reverse=True)[:10] if traj_dir.exists() else []
                if not files:
                    console.print("[dim]Завершённых задач пока нет.[/dim]")
                    continue
                t = Table(title="🗂️ Задачи (траектории)", border_style="bright_cyan")
                t.add_column("#", justify="right", style="dim")
                t.add_column("Задача", style="bold bright_cyan")
                t.add_column("Шагов", justify="right")
                t.add_column("Изменён", style="dim")
                import time as _t
                for i, f in enumerate(files, start=1):
                    steps = "?"
                    try:
                        data = json.loads(f.read_text(encoding="utf-8"))
                        steps = str(len(data.get("steps", data if isinstance(data, list) else [])))
                    except Exception:
                        pass
                    t.add_row(str(i), f.name, steps, _t.strftime("%Y-%m-%d %H:%M", _t.localtime(f.stat().st_mtime)))
                console.print(t)
                continue

            if low == "/plugins" or low == "/plugin":
                _render_plugins_tables(runtime)
                continue

            if low.startswith("/plugin "):
                parts_pl = user_in.split()
                if len(parts_pl) == 2 and parts_pl[1].lower() in ("list", "ls", "список", "show"):
                    _render_plugins_tables(runtime)
                    continue
                if len(parts_pl) >= 3 and parts_pl[2].lower() in ("on", "off", "true", "false", "1", "0"):
                    target_pl = parts_pl[1]
                    flag = parts_pl[2].lower() in ("on", "true", "1")
                    toggled = runtime.env.plugin_manager.set_enabled(target_pl, flag)
                    if not toggled:
                        root_mgr = getattr(runtime.env, "root_plugin_manager", None)
                        if root_mgr is not None:
                            toggled = root_mgr.set_enabled(target_pl, flag)
                    if toggled:
                        console.print(f"[bold green]🧩 Плагин `{target_pl}` -> {'ON' if flag else 'OFF'}[/bold green]")
                    else:
                        console.print(f"[red]Неизвестный плагин `{target_pl}`[/red]")
                else:
                    console.print("[yellow]Использование: /plugin <name> <on|off> | /plugin list[/yellow]")
                continue

            if low == "/confirm" or low.startswith("/confirm "):
                token_c = user_in[len("/confirm") :].strip()
                pending = getattr(runtime.env, "pending_confirmation", None)
                if not token_c:
                    if pending is not None:
                        console.print(
                            f"[yellow]Ожидает подтверждения:[/yellow] "
                            f"{rich_escape(str(getattr(pending, 'risk', '')))}\n"
                            f"  Цель: {rich_escape(', '.join(getattr(pending, 'targets', []) or ['—']))}\n"
                            f"  Токен: [bold]`{getattr(pending, 'token', '')}`[/bold]\n"
                            f"  Введите `/confirm {getattr(pending, 'token', '')}`"
                        )
                    else:
                        console.print("[dim]Нет ожидающих подтверждений.[/dim]")
                    continue
                if runtime.env.approve_destructive(token_c):
                    console.print(
                        f"[bold green]✅ Подтверждено: `{rich_escape(token_c)}`. "
                        "Повторите действие.[/bold green]"
                    )
                else:
                    console.print("[red]❌ Неверный токен подтверждения.[/red]")
                continue

            if low == "/os" or low.startswith("/os "):
                from vortexcode.launcher.sysinfo import (
                    OS_CHOICES,
                    collect_sysinfo,
                    normalize_os_choice,
                    render_fastfetch,
                    render_os_picker,
                    status_line as sysinfo_status_line,
                )

                arg_os = user_in[len("/os") :].strip()
                chosen: str | None = None
                if arg_os and arg_os.lower() not in ("pick", "menu", "choose", "auto"):
                    chosen = normalize_os_choice(arg_os) or None
                    if chosen is None:
                        keys = ", ".join(choice.key for choice in OS_CHOICES)
                        console.print(f"[yellow]Неизвестная ОС. Доступно: {keys}[/yellow]")
                        continue
                else:
                    chosen = render_os_picker(console)
                if chosen is None:
                    console.print("[dim]ОС не изменена (автоопределение).[/dim]")
                    continue
                info = collect_sysinfo(
                    workspace=runtime.env.workspace_dir,
                    mode=current_mode,
                    os_override=chosen,
                )
                render_fastfetch(info, console=console)
                console.print(f"[dim]{rich_escape(sysinfo_status_line(info))}[/dim]")
                continue

            if low == "/solve" or low.startswith("/solve "):
                from vortexcode.equations import (
                    EquationError,
                    format_report as format_equation_report,
                    solve_file,
                )

                arg_sv = user_in[len("/solve") :].strip()
                parts_sv = arg_sv.split()
                include_lean = any(
                    part.lower() in ("--lean", "lean") for part in parts_sv
                )
                parts_sv = [
                    part
                    for part in parts_sv
                    if part.lower() not in ("--lean", "lean")
                ]
                path_sv = (
                    Path(parts_sv[0]).expanduser()
                    if parts_sv
                    else runtime.env.workspace_dir / "equations.txt"
                )
                if not path_sv.is_file():
                    console.print(
                        f"[yellow]Файл не найден: {path_sv}. "
                        "Создайте equations.txt (по одному уравнению в строке) "
                        "или укажите путь: /solve <файл.txt> [--lean][/yellow]"
                    )
                    continue
                try:
                    results_sv = solve_file(path_sv, include_lean=include_lean)
                    console.print(
                        Panel(
                            format_equation_report(
                                results_sv, include_lean=include_lean
                            ),
                            title="🧮 Equation Solver",
                            border_style="bright_magenta",
                        )
                    )
                except (EquationError, OSError) as exc:
                    console.print(f"[red]Ошибка solve: {exc}[/red]")
                continue

            if low == "/verify" or low.startswith("/verify "):
                custom_t = user_in[len("/verify") :].strip() or None
                rep = runtime.env.harness.verify_workspace(runtime.env.workspace_dir, run_tests=True, custom_test_cmd=custom_t)
                console.print(Panel(rep.format_report(), title="⚡ ExecutionHarness Verification", border_style="green" if rep.passed else "red"))
                continue

            if low == "/trace" or low.startswith("/trace "):
                arg_tr = user_in[len("/trace") :].strip()
                out_tr = runtime.env.communicate(f"harness_trace {arg_tr}".strip())
                console.print(Panel(out_tr, title="📜 Harness Trace", border_style="cyan"))
                continue

            if low == "/inherit" or low.startswith("/inherit "):
                arg_inh = user_in[len("/inherit") :].strip()
                parts_inh = arg_inh.split()
                sub = parts_inh[0].lower() if parts_inh else "history"
                if sub == "repair":
                    tgt = " ".join(parts_inh[1:]) if len(parts_inh) > 1 else ""
                    out_inh = runtime.env.communicate(f"inherit_repair {tgt}".strip())
                elif sub == "rollback":
                    if len(parts_inh) < 2:
                        console.print("[yellow]Использование: /inherit rollback <путь> [gen][/yellow]")
                        continue
                    out_inh = runtime.env.communicate(f"inherit_rollback {' '.join(parts_inh[1:])}")
                else:
                    tgt = " ".join(parts_inh[1:]) if (parts_inh and sub == "history") else arg_inh
                    out_inh = runtime.env.communicate(f"inherit_history {tgt}".strip())
                console.print(Panel(out_inh, title="🧬 Code Inheritance & Self-Repair", border_style="bright_cyan"))
                continue

            if low == "/setup" or low.startswith("/setup "):
                from vortexcode.plugins.project_setup import ProjectAutoConfigurator

                arg_su = user_in[len("/setup") :].strip().lower()
                cfg_su = ProjectAutoConfigurator()
                if "apply" in arg_su:
                    res_su = cfg_su.apply_setup(runtime.env.workspace_dir, overwrite=("force" in arg_su))
                    console.print(Panel(f"Written: {res_su['written']}\nSkipped: {res_su['skipped']}", title="🧭 Project Setup Applied", border_style="green"))
                else:
                    prof = cfg_su.scan(runtime.env.workspace_dir)
                    console.print(Panel(cfg_su.generate_rules_markdown(prof), title="🧭 Project Stack Scan (используйте `/setup apply` для сохранения)", border_style="cyan"))
                continue

            if low.startswith("/agent "):
                parts_ag = user_in.split(None, 2)
                if len(parts_ag) < 3:
                    console.print("[yellow]Использование: /agent <architect|reviewer|debugger|tester|security> <задача>[/yellow]")
                else:
                    out_ag = runtime.env.communicate(f"delegate {parts_ag[1]} {parts_ag[2]}")
                    console.print(Panel(out_ag, title=f"🤖 Subagent: {parts_ag[1]}", border_style="bright_magenta"))
                continue

            if low.startswith("/pipeline "):
                parts_pp = user_in.split(None, 2)
                if len(parts_pp) < 2:
                    console.print("[yellow]Использование: /pipeline <feature|bugfix|security_audit|review> [задача][/yellow]")
                else:
                    task_pp = parts_pp[2] if len(parts_pp) > 2 else "Inspect and verify workspace"
                    out_pp = runtime.env.communicate(f"orchestrate {parts_pp[1]} {task_pp}")
                    console.print(Panel(out_pp, title=f"🧩 Pipeline: {parts_pp[1]}", border_style="bright_cyan"))
                continue

            if low == "/router" or low.startswith("/router "):
                arg_rt = user_in[len("/router") :].strip()
                if not arg_rt or arg_rt == "status":
                    console.print(Panel(runtime.env.communicate("router_status"), title="🌐 LLM Router Status", border_style="cyan"))
                elif arg_rt == "refresh":
                    console.print(Panel(runtime.env.communicate("router_refresh"), title="🔄 Router Catalog Refresh", border_style="green"))
                elif arg_rt == "reset":
                    get_free_router().clear_cooldowns()
                    console.print("[bold green]✅ Кулдауны и Circuit Breaker узлов сброшены.[/bold green]")
                elif arg_rt.startswith("strategy "):
                    strat_val = arg_rt.split(None, 1)[1].strip()
                    console.print(f"[bold green]{runtime.env.communicate(f'router_strategy {strat_val}')}[/bold green]")
                else:
                    console.print("[yellow]Использование: /router [status|refresh|reset|strategy <priority|latency_weighted|least_used|round_robin>][/yellow]")
                continue

            if low == "/mem" or low.startswith("/mem "):
                arg_m = user_in[len("/mem") :].strip()
                if arg_m == "graph":
                    console.print(Panel(runtime.env.communicate("mem_graph"), title="🕸️ File Change Graph", border_style="cyan"))
                elif arg_m == "compress":
                    console.print(Panel(runtime.env.communicate("mem_compress"), title="🗜️ Compressed Memory", border_style="green"))
                elif arg_m.startswith("search "):
                    q_m = arg_m[len("search ") :].strip()
                    console.print(Panel(runtime.env.communicate(f"mem_search {q_m}"), title="🧠 Memory Search", border_style="cyan"))
                else:
                    console.print("[yellow]Использование: /mem <search <запрос>|graph|compress>[/yellow]")
                continue

            if low == "/reach" or low.startswith("/reach "):
                arg_rc = user_in[len("/reach") :].strip()
                if not arg_rc or arg_rc == "doctor":
                    console.print(Panel(runtime.env.communicate("reach_doctor"), title="🌐 Agent-Reach Doctor", border_style="cyan"))
                elif arg_rc.startswith("read "):
                    console.print(Panel(runtime.env.communicate(f"web_read {arg_rc[5:].strip()}"), title="📄 Web Read", border_style="green"))
                elif arg_rc.startswith("issue "):
                    console.print(Panel(runtime.env.communicate(f"gh_issue {arg_rc[6:].strip()}"), title="🐙 GitHub Issue", border_style="cyan"))
                elif arg_rc.startswith("search "):
                    console.print(Panel(runtime.env.communicate(f"web_search {arg_rc[7:].strip()}"), title="🔎 Web Search", border_style="cyan"))
                else:
                    console.print("[yellow]Использование: /reach <doctor|search <q>|read <url>|issue <owner/repo#num>>[/yellow]")
                continue

        if user_in.startswith("!") or user_in.startswith("/aci "):
            cmd = user_in[1:].strip() if user_in.startswith("!") else user_in[5:].strip()
            out = runtime.env.communicate(cmd)
            st = runtime.env.get_state()
            console.print(
                Panel(
                    out or "(команда выполнена без вывода)",
                    title=f"[bold yellow]ACI > {cmd.splitlines()[0][:50]}[/bold yellow] [dim](Open: {st['open_file']})[/dim]",
                    border_style="yellow",
                )
            )
            continue

        # Run Autonomous Agent Harness on the user's prompt
        from vortexcode.bridge.free_llm_router import get_free_router

        router = get_free_router()
        active_colab = (runtime.colab.state.colab_tunnel_url or "").strip()
        saved_u, saved_m = load_saved_colab_url()
        if (not active_colab or active_colab.lower() in ("auto", "free", "pool")) and saved_u and saved_u.lower() not in ("auto", "free", "pool") and saved_u.startswith(("http://", "https://")):
            active_colab = saved_u
            runtime.colab.state.colab_tunnel_url = saved_u
            if saved_m:
                runtime.colab.state.model_name = saved_m

        task_text = user_in[len("/run ") :].strip() if user_in.startswith("/run ") else user_in
        if not user_in.startswith("/run"):
            doc_ctx = _recent_document_context(runtime, task_text)
            if doc_ctx:
                task_text = task_text + "\n\n" + doc_ctx
        if not user_in.startswith("/run") and is_conversational_request(task_text):
            from vortexcode.formatting import clean_model_text
            from vortexcode.model_center import get_center

            reply = ""
            try:
                conv_system = (
                    "Ты VortexCode — дружелюбный ассистент в терминале. "
                    "Это обычный разговор: отвечай кратко по-русски, НЕ создавай файлы, "
                    "не вызывай инструменты и не выводи служебные заголовки. "
                    "Если переданы вложения — учитывай их содержимое."
                )
                with console.status("[cyan]Отвечаю на вопрос…[/cyan]", spinner="dots"):
                    response = get_center().chat(_chat_messages(runtime, task_text, conv_system))
                reply = clean_model_text(str(response.get("content") or ""))
            except Exception:
                reply = ""
            if not reply:
                reply = (
                    "Я VortexCode — агент для кода и документов. "
                    "Могу создать файл, исправить код, собрать отчёт или помочь с Colab-моделью. "
                    "Опиши задачу или используй `/center`."
                )
            console.print(Panel(rich_escape(reply), title="⚡ VortexCode", border_style="bright_cyan"))
            try:
                runtime.env.memory.add_turn(str(user_in), reply)
            except Exception:
                pass
            continue
        if not user_in.startswith("/run") and getattr(runtime, "ui_mode", "build") == "plan":
            _run_plan_mode(runtime, task_text)
            continue

        if not user_in.startswith("/run") and is_new_file_request(task_text):
            suggested = suggested_filename(task_text)
            project = _start_project_for_task(runtime, task_text, suggested)
            runtime.env.open_file = None
            hint = "\n\n[Создай НОВЫЙ файл"
            if suggested:
                hint += f" `{suggested}`"
            hint += f" в папке проекта `{project.directory}`; не редактируй ранее открытые файлы.]"
            if hint.strip() not in task_text:
                task_text += hint
            console.print(
                f"[dim cyan]🆕 Проект:[/dim cyan] {rich_escape(project.directory)}"
            )
        saved_plan = str(getattr(runtime, "last_plan", "") or "")
        if (
            getattr(runtime, "ui_mode", "build") == "build"
            and saved_plan
            and re.match(r"^(выполни|реализуй|поехали|build|go|сделай)\b", task_text.strip(), re.IGNORECASE)
        ):
            task_text = f"Выполни сохранённый план:\n{saved_plan}\n\nТекущий запрос: {task_text}"
        try:
            from vortexcode.model_center import get_center

            active_model = get_center().resolve_active_model()
        except Exception:
            active_model = None
        if (
            (active_model is None or getattr(active_model, "source", "") in ("free-router",))
            and (_looks_like_document_task(task_text) or len(task_text) > 1200)
        ):
            console.print(
                "[yellow]⚠️ Активна Free LLM Pool с ограниченным контекстом. "
                "Для больших отчётов/документов используйте Colab или локальную модель: /use <id>.[/yellow]"
            )

        prev_open_f = runtime.env.open_file
        if not task_text.startswith("В файл `"):
            task_text = _detect_and_intercept_raw_code(runtime, task_text)
        active_file_for_turn = (
            runtime.env.open_file
            if (runtime.env.open_file is not None and (runtime.env.open_file != prev_open_f or task_text.startswith("В файл `")))
            else None
        )
        _apply_auto_chat_selection(runtime, port, current_mode, task_text, force=False)
        if active_file_for_turn is not None and Path(active_file_for_turn).exists():
            runtime.env.open_file = Path(active_file_for_turn)
            try:
                runtime.env.memory.pin_file(runtime.env.open_file)
            except Exception:
                pass
        cfg = runtime.load_agent_config(current_mode)
        if getattr(runtime, "fail_fast", False):
            cfg.fail_fast = True
            cfg.max_requeries = 0
        else:
            # Retry mode: let the agent keep going after a sandbox/syntax error
            # and re-query the model up to the configured limit.
            cfg.fail_fast = False
            if not cfg.max_requeries:
                cfg.max_requeries = 3
        # Auto-route document/file-creation tasks to DOCS mode: this activates the
        # DOCS verification gate, so a refusal or a text-only answer without a real
        # created file is rejected and the model is pushed to actually use tools.
        if current_mode not in ("cybersec", "audit", "math-lean") and _looks_like_document_task(task_text):
            from vortexcode.agent.mode_prompts import apply_mode_overrides

            cfg = apply_mode_overrides(cfg, "docs")
        if active_colab and active_colab.lower() not in ("auto", "free", "pool") and active_colab.startswith(("http://", "https://")):
            if hasattr(cfg.model, "colab_url"):
                cfg.model.colab_url = active_colab
            if hasattr(cfg.model, "name") and runtime.colab.state.model_name:
                cfg.model.name = runtime.colab.state.model_name
        else:
            if hasattr(cfg.model, "colab_url"):
                cfg.model.colab_url = "auto"
            if hasattr(cfg.model, "name"):
                cfg.model.name = router.get_preferred_model() or "auto"

        agent = DefaultAgent.from_config(cfg)
        agent.add_hook(RichConsoleAgentHook())

        if current_mode == "cybersec":
            ps = CyberTargetStatement(text=task_text, category="ctf")
        elif runtime.env.attachments.records:
            ps = MultimodalAttachmentStatement(text=task_text)
        else:
            ps = TextProblemStatement(text=task_text)

        files_before = set(runtime.env.edited_files)
        try:
            res = agent.run(
                env=runtime.env,
                problem_statement=ps,
                output_dir=runtime.trajectories_dir,
                interactive_shell=True,
            )
        except Exception:
            prev = getattr(runtime, "_project_prev", None)
            if prev is not None:
                try:
                    runtime.env.desktop_dir, runtime.env.cwd = prev
                except Exception:
                    pass
            runtime.active_project = None
            runtime._project_prev = None
            raise
        finally:
            _ensure_sane_terminal()

        # Report the files this turn actually created/modified (verifiable paths).
        new_files = sorted(set(runtime.env.edited_files) - files_before)
        if getattr(runtime, "active_project", None) is not None:
            _finish_project(runtime, new_files)
        existing = [f for f in new_files if Path(f).exists()]
        if existing:
            lines = []
            for f in existing[:12]:
                try:
                    size = Path(f).stat().st_size
                    lines.append(f"  • {f} ({size} байт)")
                except OSError:
                    lines.append(f"  • {f}")
            console.print(
                Panel(
                    "\n".join(lines),
                    title="📂 Созданные/изменённые файлы",
                    border_style="green",
                )
            )

        pinned_docs = _pin_created_documents(runtime, existing) if existing else 0
        if pinned_docs:
            console.print(f"[dim]📎 Документы добавлены в контекст: {pinned_docs}[/dim]")

        # Compact 1-line memory footer (do NOT re-print top status box after every turn)
        new_stats = runtime.env.memory.get_summary_stats()
        console.print(
            f"[dim cyan]  ↳ 🧠 Чат #{new_stats.get('chat_num', 1)} ({rich_escape(str(new_stats.get('chat_title', '')))}): "
            f"[bold white]{new_stats['turns']}[/bold white] диалогов | "
            f"📂 Файлов: [bold bright_green]{len(new_stats['pinned_files'])}[/bold bright_green][/dim cyan]"
        )
