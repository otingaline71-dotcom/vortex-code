"""Cross-platform system probe and fastfetch-style card for the VortexCode boot.

The module is intentionally dependency-light: Python standard library + ``rich``
(already a project dependency). It never reads secret values from the environment,
only presence/format facts used by the system card.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich import box
from rich.align import Align
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from vortexcode import CONFIG_DIR, __version__

_KNOWN_OS = ("Linux", "Windows", "Darwin")
_DOC_MODULES = ("openpyxl", "pandas", "docx")
_LOGO_WIDTH = 22


@dataclass(slots=True)
class SystemInfo:
    """Everything rendered on the boot card."""

    os_label: str = "unknown"
    os_known: bool = False
    distro_id: str = ""
    host: str = "unknown"
    kernel: str = "unknown"
    uptime: str = "unknown"
    shell: str = "unknown"
    terminal: str = "unknown"
    python: str = "unknown"
    git: str = "unknown"
    node: str = "unknown"
    cpu: str = "unknown"
    cores: str = "?"
    gpu: str = "n/a"
    memory: str = "unknown"
    workspace: str = "."
    mode: str = "DEFAULT"
    docs: str = "unknown"
    lean: str = "unknown"
    target: str = "local"
    security: str = "STRICT"
    sandbox: str = "ON"
    secrets: str = "MASKED"
    opt: str = "LEAN"
    version: str = __version__
    extras: dict[str, str] = field(default_factory=dict)

    def card_rows(self) -> list[tuple[str, str]]:
        return [
            ("OS", self.os_label),
            ("Host", self.host),
            ("Kernel", self.kernel),
            ("Uptime", self.uptime),
            ("Shell", self.shell),
            ("Terminal", self.terminal),
            ("CPU", f"{self.cpu} ({self.cores} cores)"),
            ("GPU", self.gpu),
            ("Memory", self.memory),
            ("Python", self.python),
            ("Git", self.git),
            ("Node", self.node),
            ("Docs", self.docs),
            ("Lean", self.lean),
            ("Workspace", self.workspace),
            ("Mode", self.mode),
            ("Target", self.target),
        ]


@dataclass(frozen=True)
class OSChoice:
    """A selectable OS for the fastfetch card / logo picker."""

    key: str
    label: str
    distro_id: str = ""


OS_CHOICES: tuple[OSChoice, ...] = (
    OSChoice("linux", "Linux (generic)", ""),
    OSChoice("fedora", "Fedora Linux", "fedora"),
    OSChoice("ubuntu", "Ubuntu Linux", "ubuntu"),
    OSChoice("debian", "Debian GNU/Linux", "debian"),
    OSChoice("arch", "Arch Linux", "arch"),
    OSChoice("mint", "Linux Mint", "linuxmint"),
    OSChoice("windows", "Windows 11", ""),
    OSChoice("macos", "macOS", ""),
    OSChoice("raspberrypi", "Raspberry Pi OS", "raspberrypi"),
    OSChoice("kali", "Kali Linux", "kali"),
    OSChoice("manjaro", "Manjaro Linux", "manjaro"),
    OSChoice("opensuse", "openSUSE", "opensuse"),
)
_OS_CHOICE_MAP = {choice.key: choice for choice in OS_CHOICES}
_OS_ALIASES = {
    "auto": "",
    "detect": "",
    "linuxmint": "mint",
    "osx": "macos",
    "darwin": "macos",
    "win": "windows",
    "win11": "windows",
    "raspbian": "raspberrypi",
    "raspberry": "raspberrypi",
    "pi": "raspberrypi",
    "suse": "opensuse",
}


def _run(command: list[str], timeout: float = 4.0) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip()


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _command_version(command: str, *args: str) -> str:
    executable = shutil.which(command)
    if not executable:
        return "absent"
    output = _run([executable, *args])
    return _first_line(output) if output else "present"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _detect_os() -> tuple[str, bool]:
    system = platform.system().strip()
    if system == "Darwin":
        version = platform.mac_ver()[0] or platform.release()
        return f"macOS {version}".strip(), True
    if system == "Windows":
        release = platform.release() or platform.version()
        return f"Windows {release}".strip(), True
    if system == "Linux":
        pretty = ""
        release = _read_text(Path("/etc/os-release"))
        for line in release.splitlines():
            if line.startswith("PRETTY_NAME="):
                pretty = line.split("=", 1)[1].strip().strip('"')
                break
        return (pretty or f"Linux {platform.release()}").strip(), True
    if system:
        return f"{system} {platform.release()}".strip(), False
    return "unknown", False


def _detect_distro_id() -> str:
    """Return a lowercase distro id (fedora/ubuntu/debian/arch/...)."""

    if platform.system() != "Linux":
        return ""
    release = _read_text(Path("/etc/os-release"))
    lowered = release.lower()
    if "raspbian" in lowered or "raspberry" in lowered:
        return "raspberrypi"
    id_like = ""
    for line in release.splitlines():
        if line.startswith("ID="):
            value = line.split("=", 1)[1].strip().strip('"').lower()
            if value in ("opensuse", "opensuse-leap", "opensuse-tumbleweed", "suse"):
                return "opensuse"
            if value:
                return value
        if line.startswith("ID_LIKE="):
            id_like = line.split("=", 1)[1].strip().strip('"').lower()
    for token in id_like.split():
        if token in ("suse", "opensuse"):
            return "opensuse"
    return id_like.split()[0] if id_like else ""


def _detect_shell() -> str:
    if os.name == "nt":
        if os.environ.get("PSModulePath"):
            return "PowerShell"
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return Path(comspec).name or "cmd"
    shell = os.environ.get("SHELL", "").strip()
    return Path(shell).name if shell else "sh"


def _detect_terminal() -> str:
    program = os.environ.get("TERM_PROGRAM", "").strip()
    if program:
        return program
    if os.environ.get("WT_SESSION"):
        return "Windows Terminal"
    if os.environ.get("KITTY_WINDOW_ID"):
        return "kitty"
    if os.environ.get("ALACRITTY_SOCKET"):
        return "Alacritty"
    term = os.environ.get("TERM", "").strip()
    if term and term not in ("dumb", "unknown"):
        return term
    return "tty" if sys.stdout.isatty() else "pipe"


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _detect_uptime() -> str:
    if os.name == "nt":
        try:
            import ctypes

            millis = ctypes.windll.kernel32.GetTickCount64()
            return _format_uptime(millis / 1000.0)
        except (OSError, AttributeError, ValueError):
            return "unknown"
    if sys.platform == "darwin":
        raw = _run(["sysctl", "-n", "kern.boottime"])
        marker = "sec ="
        if marker in raw:
            try:
                booted = int(raw.split(marker, 1)[1].split(",", 1)[0].strip())
                import time

                return _format_uptime(time.time() - booted)
            except (ValueError, IndexError):
                return "unknown"
        return "unknown"
    try:
        with open("/proc/uptime", encoding="utf-8") as handle:
            return _format_uptime(float(handle.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return "unknown"


def _detect_cpu() -> str:
    if sys.platform == "darwin":
        name = _run(["sysctl", "-n", "machdep.cpu.brand_string"])
        if name:
            return name
    if os.name != "nt":
        cpuinfo = _read_text(Path("/proc/cpuinfo"))
        for line in cpuinfo.splitlines():
            if line.lower().startswith("model name"):
                value = line.split(":", 1)[1].strip()
                if value:
                    return value
    return platform.processor().strip() or platform.machine() or "unknown"


def _detect_gpu() -> str:
    if shutil.which("nvidia-smi"):
        name = _run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            timeout=3.0,
        )
        first = _first_line(name)
        if first:
            return first
    if sys.platform == "darwin":
        raw = _run(["system_profiler", "SPDisplaysDataType"], timeout=6.0)
        for line in raw.splitlines():
            if "Chipset Model:" in line:
                return line.split(":", 1)[1].strip()
    return "n/a"


def _detect_memory() -> str:
    bytes_total = 0
    if os.name == "nt":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                bytes_total = int(status.ullTotalPhys)
        except (OSError, AttributeError, ValueError):
            bytes_total = 0
    elif sys.platform == "darwin":
        raw = _run(["sysctl", "-n", "hw.memsize"])
        try:
            bytes_total = int(raw)
        except ValueError:
            bytes_total = 0
    else:
        try:
            for line in _read_text(Path("/proc/meminfo")).splitlines():
                if line.startswith("MemTotal:"):
                    bytes_total = int(line.split()[1]) * 1024
                    break
        except (IndexError, ValueError):
            bytes_total = 0

    if bytes_total <= 0:
        return "unknown"
    gib = bytes_total / (1024**3)
    return f"{gib:.1f} GiB"


def _module_status(names: tuple[str, ...]) -> str:
    parts = []
    for name in names:
        try:
            found = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            found = False
        parts.append(f"{name}={'OK' if found else 'MISS'}")
    return " ".join(parts)


def _tool_status() -> str:
    parts = []
    for tool in ("lean", "lake"):
        parts.append(f"{tool}={'OK' if shutil.which(tool) else 'MISS'}")
    return " ".join(parts)


def _normalize_mode(mode: str | None) -> str:
    label = (mode or "").strip().upper().replace("-", "_")
    if label in ("", "HYBRID", "SHELL", "DEFAULT"):
        return "DEFAULT"
    if label in ("MATH_LEAN", "MATHLEAN", "LEAN", "MATH"):
        return "MATH-LEAN"
    if label in ("DOCS", "DOC"):
        return "DOCS"
    return label


def normalize_os_choice(value: str | None) -> str:
    key = (value or "").strip().lower().replace("_", "-")
    key = _OS_ALIASES.get(key, key)
    return key if key in _OS_CHOICE_MAP else ""


def _apply_os_override(info: SystemInfo, override: str | None) -> SystemInfo:
    key = normalize_os_choice(override)
    if not key:
        return info
    choice = _OS_CHOICE_MAP[key]
    info.os_label = choice.label
    info.distro_id = choice.distro_id
    info.os_known = True
    info.extras["os_override"] = choice.key
    return info


def _is_interactive() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def collect_sysinfo(
    workspace: Path | None = None,
    mode: str | None = None,
    target: str | None = None,
    os_override: str | None = None,
) -> SystemInfo:
    """Probe the machine and return a fully populated :class:`SystemInfo`."""

    os_label, os_known = _detect_os()
    policy = harness_policy()
    ws = Path(workspace or Path.cwd()).expanduser()
    try:
        ws_display = str(ws.resolve())
    except OSError:
        ws_display = str(ws)

    info = SystemInfo(
        os_label=os_label,
        os_known=os_known,
        distro_id=_detect_distro_id(),
        host=platform.node() or socket.gethostname() or "unknown",
        kernel=f"{platform.system()} {platform.release()}".strip() or "unknown",
        uptime=_detect_uptime(),
        shell=_detect_shell(),
        terminal=_detect_terminal(),
        python=f"{platform.python_version()} ({Path(sys.executable).name})",
        git=_command_version("git", "--version"),
        node=_command_version("node", "--version"),
        cpu=_detect_cpu(),
        cores=str(os.cpu_count() or "?"),
        gpu=_detect_gpu(),
        memory=_detect_memory(),
        workspace=ws_display,
        mode=_normalize_mode(mode),
        docs=_module_status(_DOC_MODULES),
        lean=_tool_status(),
        target=target or "local",
        security=str(policy.get("security", "strict")).upper(),
        opt=str(policy.get("optimization", "lean")).upper(),
    )
    return _apply_os_override(info, os_override)


_FASTFETCH_LOGO_MAP = {
    "fedora": "Fedora_small",
    "ubuntu": "ubuntu_small",
    "debian": "Debian_small",
    "arch": "arch_small",
    "linuxmint": "linuxmint_small",
    "mint": "linuxmint_small",
    "kali": "Kali_small",
    "manjaro": "manjaro_small",
    "opensuse": "opensuse_small",
    "raspberrypi": "raspbian_small",
    "linux": "Linux",
}
_FASTFETCH_CACHE: dict[str, str] = {}


def _fastfetch_logo_name(info: SystemInfo) -> str:
    if info.os_label.startswith("Windows"):
        return "Windows 11_small"
    if info.os_label.startswith("macOS"):
        return "macOS_small"
    distro = (info.distro_id or "").lower()
    return _FASTFETCH_LOGO_MAP.get(distro, "Linux")


def _fastfetch_art(logo_name: str) -> str:
    """Return the real fastfetch ASCII logo (left column) or an empty string."""

    cached = _FASTFETCH_CACHE.get(logo_name)
    if cached is not None:
        return cached
    executable = shutil.which("fastfetch")
    if not executable:
        return ""
    try:
        result = subprocess.run(
            [executable, "--logo", logo_name, "--structure", "OS", "--pipe"],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    output = (result.stdout or "").strip("\n")
    if not output:
        return ""
    lines = output.splitlines()
    split = None
    for line in lines:
        index = line.find("OS:")
        if index != -1:
            split = index
            break
    if split is None:
        art = output
    else:
        art_lines = [line[:split].rstrip() for line in lines]
        while art_lines and not art_lines[0]:
            art_lines.pop(0)
        while art_lines and not art_lines[-1]:
            art_lines.pop()
        art = "\n".join(art_lines)
    if art:
        _FASTFETCH_CACHE[logo_name] = art
    return art


def _style_for(info: SystemInfo) -> str:
    label = info.os_label
    distro = (info.distro_id or "").lower()
    if label.startswith("Windows"):
        return "bold bright_blue"
    if label.startswith("macOS"):
        return "bold bright_white"
    if distro.startswith(("ubuntu", "raspberrypi")):
        return "bold bright_red"
    if distro.startswith("debian"):
        return "bold red"
    if distro.startswith(("arch", "kali")):
        return "bold bright_cyan"
    if distro.startswith(("linuxmint", "mint", "manjaro", "opensuse")):
        return "bold bright_green"
    if distro.startswith("fedora"):
        return "bold bright_blue"
    return "bold bright_white"


def _logo_for(info: SystemInfo) -> tuple[str, str]:
    """Return (ascii_art, rich_style) for the current OS / Linux distro."""

    real_logo = _fastfetch_art(_fastfetch_logo_name(info))
    if real_logo:
        return real_logo, _style_for(info)

    if info.os_label.startswith("Windows"):
        return (
            (
                "  █████  █████\n"
                "  █████  █████\n"
                "  █████  █████\n"
                "  █████  █████\n"
                "  █████  █████\n"
                "   Windows\n"
            ),
            "bold bright_blue",
        )
    if info.os_label.startswith("macOS"):
        return (
            (
                "                    'c.\n"
                "                 ,xNMM.\n"
                "               .OMMMMo\n"
                "               OMMM0,\n"
                "     .;loddo:' loolloddol;.\n"
                "   cKMMMMMMMMMMNWMMMMMMMMMM0:\n"
                " .KMMMMMMMMMMMMMMMMMMMMMMMWd.\n"
                " XMMMMMMMMMMMMMMMMMMMMMMMX.\n"
                " ;MMMMMMMMMMMMMMMMMMMMMMMM:\n"
                " :MMMMMMMMMMMMMMMMMMMMMMMM:\n"
                " .MMMMMMMMMMMMMMMMMMMMMMMMX.\n"
                "   macOS\n"
            ),
            "bold bright_white",
        )

    distro = (info.distro_id or "").lower()
    logos: dict[str, tuple[str, str]] = {
        "fedora": (
            (
                "   ███████╗\n"
                "   ██╔════╝\n"
                "   █████╗     Fedora\n"
                "   ██╔══╝\n"
                "   ██║\n"
                "   ╚═╝\n"
            ),
            "bold bright_blue",
        ),
        "ubuntu": (
            (
                "      .-'''-.        Ubuntu\n"
                "    .'  .-.  '.\n"
                "   /   (   )   \\\n"
                "   \\    `-'    /\n"
                "    '.       .'\n"
                "      `-...-`\n"
            ),
            "bold bright_red",
        ),
        "debian": (
            (
                "      .-~~~-.\n"
                "    .'  .-.  '.      Debian\n"
                "   :   (   )   :\n"
                "    '.  `-'  .'\n"
                "      `-...-`\n"
            ),
            "bold red",
        ),
        "arch": (
            (
                "        /\\          Arch\n"
                "       /  \\\n"
                "      / /\\ \\\n"
                "     / /  \\ \\\n"
                "     \\ \\  / /\n"
                "      \\ \\/ /\n"
                "       \\  /\n"
                "        \\/\n"
            ),
            "bold bright_cyan",
        ),
        "linuxmint": (
            (
                "       .-.\n"
                "     .'   '.        Mint\n"
                "    :  ___  :\n"
                "     '.   .'\n"
                "       `-`\n"
            ),
            "bold bright_green",
        ),
        "raspberrypi": (
            (
                "      .~~.   .~~.\n"
                "     '. \\ ' ' / .'\n"
                "      ~ . . . . ~\n"
                "     / (   ) (   ) \\\n"
                "    /   ' . ' . '   \\\n"
                "   (  .   .   .   .  )\n"
                "    \\  ' . ' . ' .  /\n"
                "     '~~~~~~~~~~~~~'\n"
                "       Raspbian\n"
            ),
            "bold bright_red",
        ),
        "kali": (
            (
                "   ██╗  ██╗\n"
                "   ██║ ██╔╝\n"
                "   █████╔╝     Kali\n"
                "   ██╔═██╗\n"
                "   ██║  ██╗\n"
                "   ╚═╝  ╚═╝\n"
            ),
            "bold bright_blue",
        ),
        "manjaro": (
            (
                "   ███╗   ███╗\n"
                "   ████╗ ████║\n"
                "   ██╔████╔██║   Manjaro\n"
                "   ██║╚██╔╝██║\n"
                "   ██║ ╚═╝ ██║\n"
                "   ╚═╝     ╚═╝\n"
            ),
            "bold bright_green",
        ),
        "opensuse": (
            (
                "      .-~~~-.\n"
                "    .'  ___  '.     openSUSE\n"
                "   /  /   \\  \\\n"
                "   | |     | |\n"
                "   \\  \\___/  /\n"
                "    `-------`\n"
            ),
            "bold bright_green",
        ),
    }
    for key, payload in logos.items():
        if distro.startswith(key):
            return payload

    return (
        (
            "        .--.\n"
            "       |o_o |\n"
            "       |:_/ |\n"
            "      //   \\ \\\n"
            "     (|     | )\n"
            "    /'\\_   _/`\\\n"
            "    \\___)=(___/\n"
            "      Linux\n"
        ),
        "bold bright_white",
    )


def os_choices_table() -> Panel:
    """Build the two-column OS picker window with a fastfetch logo per choice."""

    half = (len(OS_CHOICES) + 1) // 2

    def build(choices: tuple[OSChoice, ...], start: int) -> Table:
        grid = Table.grid(padding=(0, 1))
        grid.add_column(justify="right", style="bold bright_yellow", width=3)
        grid.add_column(no_wrap=True)
        grid.add_column(no_wrap=True)
        for offset, choice in enumerate(choices):
            index = start + offset
            art, style = _logo_for(
                SystemInfo(os_label=choice.label, distro_id=choice.distro_id)
            )
            grid.add_row(
                str(index),
                Text(art, style=style),
                Text.assemble(
                    (choice.label, "bold white"),
                    ("   /", "dim"),
                    (choice.key, "dim bright_cyan"),
                ),
            )
        return grid

    outer = Table.grid(expand=True, padding=(0, 2))
    outer.add_column(ratio=1)
    outer.add_column(ratio=1)
    outer.add_row(
        build(OS_CHOICES[:half], 1),
        build(OS_CHOICES[half:], half + 1),
    )
    return Panel(
        outer,
        title="[bold bright_yellow]🖥  Выбор ОС для fastfetch-карточки[/]",
        border_style="bright_cyan",
        box=box.ROUNDED,
        padding=(0, 1),
    )


def render_os_picker(console: Console | None = None) -> str | None:
    """Render the OS selection window and return the chosen key (or None)."""

    target_console = console or Console(legacy_windows=False)
    if _is_interactive():
        try:
            from .tui import pick_os_tui

            return pick_os_tui()
        except Exception as exc:  # noqa: BLE001 - table fallback is intentional
            target_console.print(
                f"[dim]TUI недоступен ({type(exc).__name__}), использую таблицу.[/dim]"
            )
    target_console.print(os_choices_table())
    target_console.print(
        "[dim]0 — автоопределение / отмена. Можно ввести номер или имя "
        "(windows, fedora, ubuntu, debian, arch, mint, macos, raspberrypi, "
        "kali, manjaro, opensuse, linux).[/dim]"
    )
    if not _is_interactive():
        target_console.print(
            "[yellow]Неинтерактивный режим: выбор ОС пропущен, используется автоопределение.[/yellow]"
        )
        return None
    try:
        answer = input(f"Выберите ОС [1-{len(OS_CHOICES)}, 0=auto]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if answer in ("", "0"):
        return None
    if answer.isdigit() and 1 <= int(answer) <= len(OS_CHOICES):
        return OS_CHOICES[int(answer) - 1].key
    return normalize_os_choice(answer) or None


def _short_path(value: str, limit: int = 46) -> str:
    text = str(value)
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1) :]


_SESSION_KEYS = {"Mode", "Target", "Workspace", "Docs", "Lean"}


def _specs_table(info: SystemInfo, full: bool = False) -> Table:
    compact = ("OS", "Kernel", "Uptime", "Shell", "CPU", "Memory")
    specs = Table.grid(padding=(0, 1))
    specs.add_column(justify="right", no_wrap=True)
    specs.add_column(style="white")
    for key, value in info.card_rows():
        if key in _SESSION_KEYS:
            continue
        if not full and key not in compact:
            continue
        value_style = "white"
        if key == "OS":
            value_style = "bold bright_green"
        elif key == "GPU" and str(value) == "n/a":
            value_style = "dim"
        specs.add_row(
            Text(f"{key:<9}", style="bold bright_cyan"),
            Text(str(value), style=value_style),
        )
    return specs


def _label(
    label: str,
    value: object,
    label_style: str,
    value_style: str,
) -> list[tuple[str, str]]:
    return [(f"{label} ", label_style), (str(value), value_style)]


def _join(fragments: list[list[tuple[str, str]]]) -> Text:
    parts: list[tuple[str, str]] = []
    for index, fragment in enumerate(fragments):
        if index:
            parts.append(("  ·  ", "dim"))
        parts.extend(fragment)
    return Text.assemble(*parts)


def _session_lines(info: SystemInfo, width: int) -> list[Text]:
    mode = [("MODE ", "bold bright_cyan"), (f" {info.mode} ", "bold black on bright_cyan")]
    target = _label("TARGET", info.target, "bold bright_magenta", "white")
    security = _label("SEC", info.security, "bold bright_green", "white")
    sandbox = _label(
        "SANDBOX",
        info.sandbox,
        "bold bright_green",
        "green" if info.sandbox == "ON" else "bold red",
    )
    secrets = _label("SECRETS", info.secrets, "bold bright_green", "white")
    opt = _label("OPT", info.opt, "bold bright_cyan", "white")
    workspace = _label(
        "WORKSPACE",
        _short_path(info.workspace, 38),
        "bold bright_magenta",
        "dim white",
    )
    docs = _label(
        "DOCS",
        info.docs,
        "bold bright_cyan",
        "green" if "MISS" not in info.docs else "yellow",
    )
    lean = _label(
        "LEAN",
        info.lean,
        "bold bright_cyan",
        "green" if "MISS" not in info.lean else "yellow",
    )
    if width >= 110:
        return [
            _join([mode, target, security, sandbox]),
            _join([secrets, opt, workspace]),
            _join([docs, lean]),
        ]
    return [
        _join([mode, target]),
        _join([security, sandbox, secrets]),
        _join([opt, workspace]),
        _join([docs, lean]),
    ]


def _hint_lines(width: int) -> list[str]:
    items = [
        "Enter — отправить",
        "Shift+Enter — новая строка",
        "Alt+E / F2 — раскрыть",
        "Ctrl+V — вставка",
        "/help — команды",
        "/os — выбор ОС",
        "Esc — стоп",
    ]
    separator = "  ·  "
    limit = max(40, width - 4)
    lines: list[str] = []
    current = ""
    for item in items:
        candidate = item if not current else current + separator + item
        if current and len(candidate) > limit:
            lines.append(current)
            current = item
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def render_fastfetch(
    info: SystemInfo,
    console: Console | None = None,
    *,
    simple: bool = False,
    full: bool = False,
) -> None:
    """Centered OpenCode-style start card: logo, specs, session status, hints."""

    target_console = console or Console(legacy_windows=False)
    width = getattr(target_console, "width", 0) or 80
    logo_text, logo_style = _logo_for(info)
    logo = Text(logo_text, style=logo_style)
    specs = _specs_table(info, full=full)

    title = Text.assemble(
        ("◆ ", "bold bright_cyan"),
        ("VortexCode", "bold bright_yellow"),
        ("  ·  ", "dim"),
        ("OpenCode TUI", "bold bright_cyan"),
    )
    target_console.print(Align.center(title))
    target_console.print(Align.center(Text(f"v{info.version}", style="dim")))
    target_console.rule(style="dim")

    if width < 90:
        target_console.print(Align.center(logo))
        target_console.print()
        target_console.print(Align.center(specs))
    else:
        grid = Table.grid(expand=False, padding=(0, 3))
        grid.add_column(vertical="middle")
        grid.add_column(vertical="middle")
        grid.add_row(logo, specs)
        target_console.print(Align.center(grid))

    target_console.rule(style="dim")
    for line in _session_lines(info, width):
        target_console.print(Align.center(line))

    if not simple:
        target_console.print()
        for line in _hint_lines(width):
            target_console.print(Align.center(Text(line, style="dim")))


def format_fastfetch_text(info: SystemInfo) -> str:
    """Plain-text card used by tests and non-rich consumers."""

    lines = [
        f"VortexCode {info.version} — OpenCode Terminal Harness",
        f"OS        : {info.os_label}",
        f"Host      : {info.host}",
        f"Kernel    : {info.kernel}",
        f"Uptime    : {info.uptime}",
        f"Shell     : {info.shell}",
        f"Terminal  : {info.terminal}",
        f"CPU       : {info.cpu} ({info.cores} cores)",
        f"GPU       : {info.gpu}",
        f"Memory    : {info.memory}",
        f"Python    : {info.python}",
        f"Git       : {info.git}",
        f"Node      : {info.node}",
        f"Docs      : {info.docs}",
        f"Lean      : {info.lean}",
        f"Workspace : {info.workspace}",
        f"Mode      : {info.mode}",
        f"Target    : {info.target}",
        f"Security  : {info.security} (sandbox={info.sandbox}, secrets={info.secrets})",
        f"Optimize  : {info.opt}",
    ]
    return "\n".join(lines)


def status_line(info: SystemInfo | None = None, mode: str | None = None) -> str:
    """Return the compact OpenCode status line for the current session."""

    os_label = "unknown"
    if info is not None:
        os_label = info.os_label
        mode_label = info.mode
    else:
        mode_label = _normalize_mode(mode)
    if not os_label:
        os_label = "unknown"
    return (
        f"[opencode • mode: {mode_label} • os: {os_label} "
        f"• sec: STRICT • opt: LEAN]"
    )


def harness_policy() -> dict[str, Any]:
    """Load ``config/harness.yaml`` with safe defaults (never raises)."""

    defaults: dict[str, Any] = {
        "tui": "opencode",
        "security": "strict",
        "optimization": "lean",
        "boot": {
            "enabled": True,
            "target_seconds": 24,
            "min_seconds": 20,
            "max_seconds": 30,
            "fastfetch": True,
        },
        "modes": {"default": "DEFAULT", "docs": "DOCS", "math_lean": "MATH-LEAN"},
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
    if not isinstance(section, dict):
        return defaults

    merged = dict(defaults)
    for key in ("tui", "security", "optimization"):
        if key in section:
            merged[key] = section[key]
    boot = section.get("boot")
    if isinstance(boot, dict):
        merged["boot"] = {**defaults["boot"], **boot}
    modes = section.get("modes")
    if isinstance(modes, dict):
        merged["modes"] = {**defaults["modes"], **modes}
    status = section.get("status_line")
    if isinstance(status, dict):
        merged["status_line"] = status
    return merged
