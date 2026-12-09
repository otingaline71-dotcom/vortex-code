"""Create per-project folders with run launchers and clickable desktop shortcuts."""

from __future__ import annotations

import ast
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

PROJECT_EXTENSIONS = (
    ".py", ".js", ".ts", ".html", ".css", ".json", ".md", ".txt", ".sh", ".bat",
    ".cmd", ".ipynb", ".toml", ".yaml", ".yml", ".env.example", ".sql",
)
PRIORITY_NAMES = (
    "main.py", "app.py", "bot.py", "calculator.py", "index.py", "run.py",
    "main.js", "index.html", "index.js", "run.sh",
)
_IMPORT_PACKAGES = {
    "telebot": "pyTelegramBotAPI",
    "telegram": "python-telegram-bot",
    "PIL": "Pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
    "yaml": "pyyaml",
    "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv",
    "discord": "discord.py",
    "serial": "pyserial",
    "Crypto": "pycryptodome",
    "OpenSSL": "pyOpenSSL",
}


@dataclass
class ProjectInfo:
    name: str
    slug: str
    directory: str
    entry: str = ""
    launcher: str = ""
    shortcut: str = ""
    folder_link: str = ""
    copies: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def file_url(self) -> str:
        return Path(self.directory).as_uri()

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["file_url"] = self.file_url
        return data


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^\w.\- ]+", "", value or "", flags=re.UNICODE).strip()
    cleaned = re.sub(r"\s+", "-", cleaned)
    return (cleaned[:48].strip(".-_") or "project").lower()


def _desktop_dir() -> Path:
    env = os.environ.get("VORTEX_DESKTOP_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    for name in ("Рабочий стол", "Desktop"):
        candidate = Path.home() / name
        if candidate.is_dir():
            return candidate
    fallback = Path.home() / "Desktop"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def projects_root(desktop_dir: Path | None = None) -> Path:
    env = os.environ.get("VORTEX_PROJECTS_DIR", "").strip()
    root = Path(env).expanduser().resolve() if env else (desktop_dir or _desktop_dir()) / "VortexProjects"
    root.mkdir(parents=True, exist_ok=True)
    return root


def project_name_for(text: str) -> str:
    """Short human name for a project request."""

    low = (text or "").lower()
    mapping = (
        ("калькулятор", "Calculator"),
        ("бот", "Telegram Bot"),
        ("игр", "Game"),
        ("парсер", "Parser"),
        ("таймер", "Timer"),
        ("напомин", "Reminder"),
        ("конвертер", "Converter"),
        ("переводчик", "Translator"),
        ("сайт", "Website"),
        ("todo", "Todo App"),
    )
    for needle, name in mapping:
        if needle in low:
            return name
    words = [w for w in re.split(r"\s+", text.strip()) if w]
    return " ".join(words[:3])[:40] or "Project"


def detect_entry(directory: Path, preferred: str | None = None) -> Path | None:
    if preferred:
        candidate = Path(preferred)
        if not candidate.is_absolute():
            candidate = directory / candidate
        if candidate.is_file():
            return candidate
    for name in PRIORITY_NAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    for suffix in (".py", ".html", ".js", ".sh", ".ipynb"):
        matches = sorted(directory.glob(f"*{suffix}"))
        if matches:
            return matches[0]
    return None


def prepare_project(
    name: str,
    desktop_dir: Path | None = None,
    project_root: Path | None = None,
) -> ProjectInfo:
    slug = _slugify(name)
    root = project_root or projects_root(desktop_dir=desktop_dir)
    directory = root / slug
    directory.mkdir(parents=True, exist_ok=True)
    return ProjectInfo(name=name, slug=slug, directory=str(directory))


def _run_command(entry: Path) -> tuple[str, str]:
    suffix = entry.suffix.lower()
    if suffix == ".py":
        return "python3", f'"{entry.name}"'
    if suffix == ".js":
        return "node", f'"{entry.name}"'
    if suffix == ".html":
        return "xdg-open", f'"{entry.name}"'
    if suffix == ".sh":
        return "bash", f'"{entry.name}"'
    if suffix == ".ipynb":
        return "jupyter", f'notebook "{entry.name}"'
    return "python3", f'"{entry.name}"'


def _write_launchers(project: ProjectInfo, entry: Path) -> None:
    directory = Path(project.directory)
    runner, args = _run_command(entry)
    run_sh = f'''#!/usr/bin/env bash
set -e
cd -- "$(dirname -- "$0")"
if [ -f requirements.txt ] && [ ! -d .venv ]; then
  python3 -m venv .venv
  . .venv/bin/activate
  python3 -m pip install --disable-pip-version-check -q -r requirements.txt || true
fi
if [ -f .venv/bin/activate ]; then
  . .venv/bin/activate
fi
exec {runner} {args}
'''
    run_path = directory / "run.sh"
    run_path.write_text(run_sh, encoding="utf-8")
    run_path.chmod(run_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    project.launcher = str(run_path)

    if entry.suffix.lower() == ".html":
        run_cmd = f'''@echo off
cd /d "%~dp0"
start "" "{entry.name}"
'''
    else:
        run_cmd = f'''@echo off
cd /d "%~dp0"
if exist requirements.txt if not exist .venv python -m venv .venv
if exist .venv\\Scripts\\activate.bat call .venv\\Scripts\\activate.bat
{ 'python' if entry.suffix.lower() in ('.py', '.ipynb') else runner } {args}
pause
'''
    (directory / "run.cmd").write_text(run_cmd.replace('python "', 'python "'), encoding="utf-8")


def _write_shortcuts(project: ProjectInfo, entry: Path) -> None:
    directory = Path(project.directory)
    desktop = _desktop_dir()
    display_name = project.name[:60]
    if sys.platform == "win32":
        shortcut = desktop / f"{display_name}.cmd"
        shortcut.write_text(
            f'@echo off\nstart "" explorer "{directory}"\ncd /d "{directory}"\ncall "{Path(project.launcher).name}"\n',
            encoding="utf-8",
        )
        project.shortcut = str(shortcut)
        url_file = desktop / f"{display_name} (folder).url"
        url_file.write_text(f"[InternetShortcut]\nURL={directory.as_uri()}\n", encoding="utf-8")
        project.folder_link = str(url_file)
        return

    shortcut = desktop / f"{display_name}.desktop"
    exec_line = (
        f'bash -lc \'cd {shlex_quote(str(directory))} && '
        f'(command -v xdg-open >/dev/null 2>&1 && xdg-open . >/dev/null 2>&1 &) ; '
        f'bash {shlex_quote(Path(project.launcher).name)}\''
    )
    shortcut.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        f"Name={display_name}\n"
        f"Comment=VortexCode project launcher ({entry.name})\n"
        f"Path={directory}\n"
        f"Exec={exec_line}\n"
        "Terminal=true\n"
        "Icon=utilities-terminal\n"
        "Categories=Development;\n",
        encoding="utf-8",
    )
    shortcut.chmod(shortcut.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    try:
        subprocess.run(["gio", "set", str(shortcut), "metadata::trusted", "true"], capture_output=True, timeout=5, check=False)
    except Exception:
        pass
    project.shortcut = str(shortcut)

    link = desktop / display_name
    try:
        if link.is_symlink() and Path(os.readlink(link)).resolve() == directory.resolve():
            project.folder_link = str(link)
        elif not link.exists():
            link.symlink_to(directory, target_is_directory=True)
            project.folder_link = str(link)
        else:
            project.warnings.append(f"Ярлык папки уже существует и не перезаписан: {link}")
    except OSError as exc:
        project.warnings.append(f"Не удалось создать ярлык папки: {exc}")


def shlex_quote(value: str) -> str:
    import shlex

    return shlex.quote(value)


def generate_requirements(directory: Path) -> Path | None:
    """Infer third-party requirements from Python imports (never overwrites user file)."""

    requirements = directory / "requirements.txt"
    if requirements.exists():
        return requirements
    packages: set[str] = set()
    stdlib = set(getattr(sys, "stdlib_module_names", set()))
    local_modules = {path.stem for path in directory.glob("*.py")}
    for path in directory.glob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            for name in names:
                root = name.split(".")[0]
                if root in stdlib or root in local_modules or root.startswith("_"):
                    continue
                packages.add(_IMPORT_PACKAGES.get(root, root))
    if not packages:
        return None
    requirements.write_text("\n".join(sorted(packages)) + "\n", encoding="utf-8")
    return requirements


def finalize_project(
    name: str,
    directory: Path | str,
    entry: str | None = None,
    extra_files: list[str] | None = None,
    desktop_dir: Path | None = None,
) -> ProjectInfo:
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    project = ProjectInfo(name=name, slug=_slugify(name), directory=str(directory))
    for raw in extra_files or []:
        source = Path(raw)
        if not source.is_file():
            continue
        if source.parent.resolve() == directory:
            continue
        target = directory / source.name
        try:
            shutil.copy2(source, target)
            project.copies.append(str(target))
        except OSError as exc:
            project.warnings.append(f"Не удалось скопировать {source.name}: {exc}")
    entry_path = detect_entry(directory, entry)
    if entry_path is None:
        raise ValueError(f"В проекте {directory} не найден запускаемый файл (.py/.html/.js/.sh/.ipynb).")
    project.entry = str(entry_path)
    generate_requirements(directory)
    _write_launchers(project, entry_path)
    _write_shortcuts(project, entry_path)
    readme = directory / "README.md"
    if not readme.exists():
        readme.write_text(
            f"# {name}\n\n"
            f"Запуск: `bash run.sh` или двойной клик по ярлыку «{name}» на Рабочем столе.\n"
            f"Главный файл: `{entry_path.name}`\n",
            encoding="utf-8",
        )
    return project


def copy_files_to_project(
    name: str,
    files: list[str],
    entry: str | None = None,
    desktop_dir: Path | None = None,
) -> ProjectInfo:
    project = prepare_project(name, desktop_dir=desktop_dir)
    result = finalize_project(name, project.directory, entry=entry, extra_files=files, desktop_dir=desktop_dir)
    return result
