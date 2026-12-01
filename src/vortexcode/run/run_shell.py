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

import re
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
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.table import Table

from vortexcode import REPO_ROOT, __version__
from vortexcode.agent.agents import DefaultAgent
from vortexcode.agent.problem_statement import (
    CyberTargetStatement,
    MultimodalAttachmentStatement,
    TextProblemStatement,
)
from vortexcode.bridge.client_port_server import create_app
from vortexcode.bridge.colab_connector import read_windows_clipboard
from vortexcode.environment.sandbox import verify_file_in_sandbox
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

CYBER_LOGO = r"""[bold bright_cyan]┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓[/bold bright_cyan]
[bold bright_cyan]┃[/bold bright_cyan]  [bold bright_yellow]⚡ VORTEXCODE NEURAL HARNESS[/bold bright_yellow]  [dim]│[/dim]  [bold bright_green]OPENCODE SWE + ENIGMA CYBERSEC[/bold bright_green]  [dim]│[/dim]  [bold magenta]🔋 COLAB 27B GPU[/bold magenta]
[bold bright_cyan]┣━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┫[/bold bright_cyan]
[bold bright_cyan] ██╗   ██╗ ██████╗ ██████╗ ████████╗███████╗██╗  ██╗[/bold bright_cyan] [bold bright_magenta] ██████╗ ██████╗ ██████╗ ███████╗[/bold bright_magenta]
[bold bright_cyan] ██║   ██║██╔═══██╗██╔══██╗╚══██╔══╝██╔════╝╚██╗██╔╝[/bold bright_cyan] [bold bright_magenta]██╔════╝██╔═══██╗██╔══██╗██╔════╝[/bold bright_magenta]
[bold cyan] ██║   ██║██║   ██║██████╔╝   ██║   █████╗   ╚███╔╝ [/bold cyan] [bold magenta]██║     ██║   ██║██║  ██║█████╗  [/bold magenta]
[bold cyan] ╚██╗ ██╔╝██║   ██║██╔══██╗   ██║   ██╔══╝   ██╔██╗ [/bold cyan] [bold magenta]██║     ██║   ██║██║  ██║██╔══╝  [/bold magenta]
[bold bright_magenta]  ╚████╔╝ ╚██████╔╝██║  ██║   ██║   ███████╗██╔╝ ██╗[/bold bright_magenta] [bold bright_cyan]╚██████╗╚██████╔╝██████╔╝███████╗[/bold bright_cyan]
[bold bright_magenta]   ╚═══╝   ╚═════╝ ╚═╝  ╚═╝   ╚═╝   ╚══════╝╚═╝  ╚═╝[/bold bright_magenta] [bold bright_cyan] ╚═════╝ ╚═════╝ ╚═════╝ ╚══════╝[/bold bright_cyan]
[bold bright_magenta]┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┛[/bold bright_magenta]
  [bold cyan]▸ [white]Alt+E /expand[/white] раскрыть код[/bold cyan]  [dim]•[/dim]  [bold green]▸ [white]/paste[/white] длинный код[/bold green]  [dim]•[/dim]  [bold yellow]▸ [white]Esc[/white] стоп[/bold yellow]  [dim]•[/dim]  [bold magenta]▸ [white]/help[/white] команды[/bold magenta]
  [dim]GitHub: https://github.com/otingaline71-dotcom/vortex-code[/dim]"""


def play_boot_animation(port: int, colab_url: str | None) -> None:
    console.print(CYBER_LOGO)
    ep_raw = (colab_url or "").strip()
    if not ep_raw or ep_raw.lower() in ("auto", "free", "pool"):
        target_label = "🌐 Free LLM API Pool (Auto-Failover: DeepSeek-V4 / North-Mini-Code / Nemotron-550B / Codestral / GPT-5.6 / Qwen3.8)"
    else:
        target_label = f"Google Colab ({ep_raw})"
    steps = [
        "Загрузка ядра Agent-Computer Interface (ACI Harness)...",
        "Инициализация памяти ИИ и файлового контекста (.vortex_memory/CONTEXT.md)...",
        "Подключение модулей EnIGMA CyberSec (VulnScan, FlagScan, BinaryInspect)...",
        f"Открытие локального шлюза Client Port (http://127.0.0.1:{port})...",
        f"Подключение пула моделей: {target_label}...",
    ]
    with Progress(
        SpinnerColumn(style="bright_cyan"),
        TextColumn("[bold bright_green]🔋 ⚡[/bold bright_green]"),
        BarColumn(bar_width=28, style="magenta", complete_style="bright_green"),
        TextColumn("[bold bright_yellow]{task.percentage:>3.0f}%[/bold bright_yellow]"),
        TextColumn("[bold cyan]{task.description}[/bold cyan]"),
        console=console,
        transient=True,
    ) as progress:
        task = progress.add_task("Запуск VortexCode...", total=len(steps))
        for step_text in steps:
            progress.update(task, description=step_text)
            time.sleep(0.10)
            progress.advance(task)
    console.print(
        f"[bold bright_green]✅ 🔋 ██████████╟⚡ 100%[/bold bright_green] [dim cyan]Ядро готово ({target_label})[/dim cyan]"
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
                HTML("<ansibrightcyan><b>╚═&gt; </b></ansibrightcyan>"),
                prompt_continuation="   ║ ",
                multiline=True,
            )
            return re.sub(r"[ \t]*\\\n", "\n", raw)
        except NoConsoleScreenBufferError:
            pass
    first = console.input("[bold bright_cyan]╚═>[/bold bright_cyan] ")
    lines = [first]
    while _needs_more_lines("\n".join(lines)):
        lines.append(console.input("[bold bright_cyan]   ║[/bold bright_cyan] "))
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

    ws_dir = Path(runtime.env.workspace_dir).resolve()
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

    if low == "/context":
        console.print("[yellow]Использование: `/context <путь к файлу> [запрос]`[/yellow]")
        return None, True

    if low.startswith("/attach "):
        target, trailing = _split_path_and_trailing_prompt(stripped[8:], base_dir=ws_dir, allow_url=True)
        if not target:
            console.print("[yellow]Укажите путь к файлу или URL после `/attach`.[/yellow]")
            return None, True
        try:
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
                        runtime.env.open_file = orig_p
                    except Exception:
                        pass
            console.print(
                Panel(
                    rec.to_markdown_block(include_base64_images=False),
                    title=f"[bold green]📎 Прикреплен: {rec.name}[/bold green]",
                    border_style="green",
                )
            )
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


def _render_free_models_table() -> None:
    from vortexcode.bridge.free_llm_router import get_free_router

    router = get_free_router()
    rows = router.list_nodes_status()
    table = Table(
        title="🌐 Free LLM API Pool (awesome-free-llm-apis + public-apis | авто-переключение при лимитах)",
        border_style="bright_cyan",
        show_lines=False,
    )
    table.add_column("#", justify="right", style="bold white", width=3)
    table.add_column("ID / Алиас", style="bold bright_cyan")
    table.add_column("Провайдер", style="magenta")
    table.add_column("Модель API", style="white")
    table.add_column("Контекст", justify="right", style="cyan")
    table.add_column("Статус", style="bold")
    table.add_column("Запр.", justify="right", style="dim")

    pref = router.get_preferred_model()
    for r in rows:
        id_str = f"★ {r['id']}" if r["selected"] else str(r["id"])
        ctx_k = f"{r['context_window'] // 1000}K"
        if r["status"] == "active":
            st_badge = f"[bold green]🟢 {r['detail']}[/bold green]"
        elif r["status"] == "cooldown":
            st_badge = f"[bold yellow]⏳ {r['detail']}[/bold yellow]"
        else:
            st_badge = f"[dim]🔑 {r['detail']}[/dim]"
        table.add_row(
            str(r["num"]),
            id_str,
            r["provider"],
            r["model"],
            ctx_k,
            st_badge,
            f"{r['ok']}/{r['fail']}",
        )
    console.print(table)
    console.print(
        f"[dim]Текущий режим: [bold bright_green]{pref}[/bold bright_green] | "
        "Сменить модель: [white]/model <№ или id или auto>[/white] | "
        "Добавить бесплатный ключ: [white]/apikey <groq|gemini|openrouter|zai|cohere|nvidia> <ключ>[/white][/dim]"
    )


def render_top_memory_context_bar(runtime, port: int, mode: str) -> None:
    """Renders the top AI Memory & File Context status panel."""
    from vortexcode.bridge.free_llm_router import get_free_router

    mem = runtime.env.memory.get_summary_stats()
    pinned = mem["pinned_files"]
    pinned_str = ", ".join(pinned[-5:]) if pinned else "нет (создайте файл или /context <путь>)"
    att_list = [r.name for r in runtime.env.attachments.records]
    att_str = ", ".join(att_list) if att_list else "нет (/attach <путь>)"
    open_f = Path(runtime.env.open_file).name if runtime.env.open_file else "нет"
    chat_label = f"#{mem.get('chat_num', 1)} {mem.get('chat_title', 'Основной чат')} (всего: {mem.get('chats_count', 1)})"

    ep_url = (getattr(runtime.colab.state, "colab_tunnel_url", "") or "").strip()
    if ep_url and ep_url.lower() not in ("auto", "free", "pool") and ep_url.startswith(("http://", "https://")):
        llm_label = f"☁️ Colab: {runtime.colab.state.model_name}"
    else:
        llm_label = f"🌐 {get_free_router().get_active_summary()}"

    grid = Table.grid(expand=True, padding=(0, 2))
    grid.add_column(style="bold bright_cyan", ratio=1)
    grid.add_column(style="bold bright_magenta", ratio=1)

    left_col = (
        f"[bold cyan]💬 Чат:[/bold cyan] [bright_white]{rich_escape(chat_label)}[/bright_white]\n"
        f"[bold cyan]🧠 Память ИИ:[/bold cyan] [white]{mem['turns']} диалогов | {mem['facts']} заметок[/white]\n"
        f"[bold cyan]📂 Файловый контекст:[/bold cyan] [bright_green]{rich_escape(pinned_str)}[/bright_green]\n"
        f"[bold cyan]📎 Прикрепления:[/bold cyan] [yellow]{rich_escape(att_str)}[/yellow]\n"
        f"[bold cyan]💾 Папка вывода:[/bold cyan] [white]{rich_escape(str(runtime.env.cwd))}[/white]"
    )
    auto_mode = str(mem.get("auto_chat", "on")).upper()
    auto_badge = {
        "ON": "[bold green]ON (авто + новые)[/bold green]",
        "SWITCH": "[bold cyan]SWITCH (только существующие)[/bold cyan]",
        "OFF": "[dim]OFF[/dim]",
    }.get(auto_mode, auto_mode)
    sb_badge = (
        "[bold green]ВКЛ (автопроверка)[/bold green]"
        if getattr(runtime.env, "last_sandbox_passed", True)
        else "[bold red]ОШИБКА В ФАЙЛЕ[/bold red]"
    )
    right_col = (
        f"[bold magenta]🤖 Интеллект API:[/bold magenta] [bright_green]{rich_escape(llm_label)}[/bright_green]\n"
        f"[bold magenta]🔌 Client Port:[/bold magenta] [white]http://127.0.0.1:{port}[/white] | [bold]Режим:[/bold] [bright_yellow]{mode.upper()}[/bright_yellow]\n"
        f"[bold magenta]📄 Открытый файл:[/bold magenta] [white]{rich_escape(open_f)}[/white]\n"
        f"[bold magenta]🛡️ Песочница:[/bold magenta] {sb_badge} | 🎯 Авточат: {auto_badge}"
    )
    grid.add_row(left_col, right_col)

    console.print(
        Panel(
            grid,
            title="[bold bright_cyan]╔══ 🧠 AI MEMORY & FILE CONTEXT BAR ══╗[/bold bright_cyan]",
            subtitle="[dim]Esc — стоп генерации • /models — пул LLM API • /chats — чаты • /help — команды[/dim]",
            box=box.ROUNDED,
            border_style="bright_blue",
        )
    )


def print_help_panel() -> None:
    tbl = Table.grid(padding=(0, 2))
    tbl.add_column(style="bold bright_cyan", no_wrap=True)
    tbl.add_column(style="white")

    commands_help = [
        ("/models, /apis", "Список бесплатных LLM API и статусов переключения"),
        ("/model <№|id|auto>", "Выбрать основную модель или вернуть auto-балансировку"),
        ("/apikey <prov> <key>", "Добавить ключ (groq, gemini, openrouter, zai, cohere, nvidia)"),
        ("/sandbox [путь]", "Проверка кода в песочнице: AST + безопасный прогон (/test)"),
        ("/paste [запрос]", "Вставить код из буфера обмена в файл (/clip, /вставить)"),
        ("/expand, Alt+E, F2", "Раскрыть последний код полностью с подсветкой (/code)"),
        ("/multi, Shift+Enter", "Многострочный ввод; Ctrl+V длинного кода сворачивается сам"),
        ("/chats, /back", "Меню чатов (выбор, создание, удаление)"),
        ("/new [название]", "Создать новый изолированный чат и войти в него"),
        ("/chat <№|имя|auto>", "Переключить чат или подобрать по теме (/chat auto <тема>)"),
        ("/autochat <on|switch|off>", "Режим автоподбора чата (создавать / только существующие)"),
        ("/context <путь> [задача]", "Закрепить файл в контексте (можно сразу с задачей)"),
        ("/remember <текст>", "Добавить заметку в память (.vortex_memory/CONTEXT.md)"),
        ("/attach <путь> [задача]", "Прикрепить файл/скриншот/URL  |  /colab <url|off> — GPU"),
        ("/mode <режим>", "Профиль: coder | swe | hybrid | cybersec"),
        ("/plugins, /plugin <id> on|off", "Все плагины: встроенные + пользовательские (plugins/)"),
        ("/update [check|plugins]", "Обновить код: git pull + pip + перезагрузка (/update check — проверка)"),
        ("/verify, /trace [run_id]", "Запуск ExecutionHarness верификации и трассировка шагов"),
        ("/inherit [history|repair|rollback]", "Наследование кода (родословная, авто-ремонт, откат)"),
        ("/setup [apply], /agent, /pipeline", "Автонастройка стека проекта, вызов субагента или пайплайна"),
        ("/router [strategy|refresh|reset]", "Статус, стратегия и обновление каталога Free LLM Router"),
        ("/mem [search|graph|compress]", "Поиск FTS5, граф изменений файлов и сжатие памяти"),
        ("/reach [search|read|issue|doctor]", "Agent-Reach веб-поиск, GitHub Issues и чтение URL в Markdown"),
        ("!<команда>", "Выполнить ACI-команду напрямую (!open app.py, !vuln_scan .)"),
        ("Esc", "Мгновенно остановить генерацию ответа"),
    ]
    for cmd_col, desc_col in commands_help:
        tbl.add_row(rich_escape(cmd_col), desc_col)

    console.print(
        Panel(
            tbl,
            title="[bold bright_cyan]📖 Справка по командам VortexCode[/bold bright_cyan]",
            box=box.ROUNDED,
            border_style="cyan",
            padding=(0, 1),
        )
    )


def _soft_reload_runtime(runtime: Any, port: int, current_mode: str) -> None:
    """Перезагрузить модули ядра и перерисовать интерфейс без выхода из оболочки."""
    import importlib

    import vortexcode.agent.agents as _ag
    import vortexcode.agent.models as _md
    import vortexcode.bridge.colab_connector as _cc
    import vortexcode.bridge.free_llm_router as _flr
    import vortexcode.environment.vortex_env as _ve
    import vortexcode.memory.context_memory as _cm
    import vortexcode.tools.parsing as _pr

    for _mod in (_cc, _flr, _cm, _md, _pr, _ve, _ag):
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
    play_boot_animation(port, runtime.colab.state.colab_tunnel_url)
    render_top_memory_context_bar(runtime, port, current_mode)
    print_help_panel()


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
        play_boot_animation(port, runtime.colab.state.colab_tunnel_url)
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
        play_boot_animation(port, "auto")
        console.print(
            "[bold green]🌐 Активен пул бесплатных LLM API (без Colab и ключей):[/bold green] "
            "[cyan]DeepSeek-V4 / North-Mini-Code / Nemotron-550B / Codestral / GPT-5.6 / Qwen3.8[/cyan]\n"
            "[dim]При лимите (429) или сбое провайдера агент автоматически переключается на следующую модель (`/models` — список).[/dim]"
        )

    for att in attachments or []:
        try:
            runtime.env.attachments.attach_path(att)
        except Exception as exc:
            console.print(f"[yellow]⚠️ Не удалось прикрепить {att}: {exc}[/yellow]")

    render_top_memory_context_bar(runtime, port, current_mode)
    print_help_panel()

    while True:
        try:
            _ensure_sane_terminal()
            mem_stats = runtime.env.memory.get_summary_stats()
            att_count = len(runtime.env.attachments.records)
            files_count = len(mem_stats["pinned_files"])
            chat_title = str(mem_stats.get("chat_title") or "Чат")
            if len(chat_title) > 22:
                chat_title = chat_title[:21] + "…"
            console.print(
                f"\n[bold bright_cyan]╔═[/bold bright_cyan][bold magenta]vortex({current_mode})[/bold magenta]"
                f"[dim][💬:#{mem_stats.get('chat_num', 1)} {rich_escape(chat_title)} | 🧠:{mem_stats['turns']} | 📂:{files_count} | 📎:{att_count}][/dim]"
            )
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

            if low == "/help":
                render_top_memory_context_bar(runtime, port, current_mode)
                print_help_panel()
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
                ctx_text = runtime.env.memory.md_path.read_text(encoding="utf-8", errors="replace")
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

            if low in ("/models", "/apis", "/pool"):
                _render_free_models_table()
                continue

            if low == "/model" or low.startswith("/model "):
                from vortexcode.bridge.free_llm_router import get_free_router

                arg_m = user_in[6:].strip() if len(user_in) > 6 else ""
                router = get_free_router()
                if not arg_m:
                    _render_free_models_table()
                    continue
                try:
                    msg = router.set_preferred_model(arg_m)
                    runtime.colab.state.colab_tunnel_url = "auto"
                    runtime.colab.state.model_name = router.get_preferred_model()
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
                        "Бесплатные провайдеры (`awesome-free-llm-apis`): `groq`, `gemini`, `openrouter`, `zai`, `cohere`, `nvidia`, `kilo`, `llm7`.\n"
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
                if len(parts) >= 2 and parts[1].lower() in ("off", "free", "pool", "clear", "none"):
                    runtime.colab.state.colab_tunnel_url = "auto"
                    runtime.colab.state.model_name = get_free_router().get_preferred_model()
                    console.print("[bold green]🌐 Colab отключён — активен режим Free LLM API Pool (auto).[/bold green]")
                    render_top_memory_context_bar(runtime, port, current_mode)
                    continue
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
                if len(parts) > 1 and parts[1].lower() in ("coder", "swe", "cybersec", "audit", "hybrid"):
                    current_mode = parts[1].lower()
                    console.print(f"[bold green]🛡️ Режим поведения переключен на:[/bold green] {current_mode.upper()} (профиль кодера)")
                    render_top_memory_context_bar(runtime, port, current_mode)
                else:
                    console.print("[yellow]Доступные режимы: /mode coder | /mode swe | /mode hybrid | /mode cybersec | /mode audit[/yellow]")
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

        try:
            res = agent.run(
                env=runtime.env,
                problem_statement=ps,
                output_dir=runtime.trajectories_dir,
                interactive_shell=True,
            )
        finally:
            _ensure_sane_terminal()

        # Compact 1-line memory footer (do NOT re-print top status box after every turn)
        new_stats = runtime.env.memory.get_summary_stats()
        console.print(
            f"[dim cyan]  ↳ 🧠 Чат #{new_stats.get('chat_num', 1)} ({rich_escape(str(new_stats.get('chat_title', '')))}): "
            f"[bold white]{new_stats['turns']}[/bold white] диалогов | "
            f"📂 Файлов: [bold bright_green]{len(new_stats['pinned_files'])}[/bold bright_green][/dim cyan]"
        )
