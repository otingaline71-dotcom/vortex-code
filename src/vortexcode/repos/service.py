"""Safe GitHub repository workflow used by CLI, TUI and agent tools."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlparse

GITHUB_RE = re.compile(r"^(?:https://github\.com/|git@github\.com:)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?/?$")
TEXT_EXTENSIONS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".scss", ".json", ".md",
    ".txt", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sh", ".bat", ".ps1",
    ".sql", ".c", ".h", ".cpp", ".hpp", ".go", ".rs", ".java", ".kt", ".rb", ".php",
}


@dataclass
class RepoInfo:
    name: str
    path: str
    url: str = ""
    branch: str = ""
    files: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @property
    def file_url(self) -> str:
        return Path(self.path).as_uri()


def _desktop() -> Path:
    for name in ("Рабочий стол", "Desktop"):
        candidate = Path.home() / name
        if candidate.is_dir():
            return candidate
    return Path.home() / "Desktop"


def repos_root() -> Path:
    env = os.environ.get("VORTEX_REPOS_DIR", "").strip()
    root = Path(env).expanduser().resolve() if env else _desktop() / "VortexProjects" / "repos"
    root.mkdir(parents=True, exist_ok=True)
    return root


def validate_github_url(url: str) -> str:
    value = (url or "").strip()
    if not GITHUB_RE.match(value):
        raise ValueError("Разрешены только GitHub-репозитории: https://github.com/<owner>/<repo>")
    parsed = urlparse(value if value.startswith("https://") else value.replace(":", "://", 1))
    if value.startswith("https://github.com/") and parsed.scheme != "https":
        raise ValueError("GitHub URL должен использовать HTTPS.")
    return value


def _repo_name(url: str) -> str:
    clean = url.rstrip("/").removesuffix(".git")
    name = clean.rsplit("/", 1)[-1] if "/" in clean else clean
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip(".-") or "repo"


def _git(path: Path, args: list[str], timeout: float = 120.0) -> tuple[int, str]:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(path),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return result.returncode, ((result.stdout or "") + (result.stderr or "")).strip()


def git_available() -> bool:
    return bool(shutil.which("git"))


def clone_repo(url: str, name: str | None = None, branch: str | None = None) -> RepoInfo:
    url = validate_github_url(url)
    if not git_available():
        raise RuntimeError("git не установлен.")
    repo_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", (name or _repo_name(url))).strip(".-") or "repo"
    dest = repos_root() / repo_name
    if dest.exists():
        raise FileExistsError(f"Папка уже существует: {dest}")
    args = ["clone", "--depth", "1"]
    if branch:
        args += ["--branch", branch]
    args += [url, str(dest)]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=900, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"git clone не запустился: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"git clone failed: {(result.stderr or result.stdout)[-800:]}")
    info = repo_status(dest, url=url)
    write_repo_profile(info)
    return info


def _list_files(root: Path, limit: int = 500) -> list[str]:
    rows: list[str] = []
    for path in root.rglob("*"):
        if len(rows) >= limit:
            break
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in (".git", ".venv", "node_modules", "__pycache__", "dist", "build") for part in rel_parts):
            continue
        if path.suffix.lower() in TEXT_EXTENSIONS:
            rows.append(str(path.relative_to(root)))
    return sorted(rows)


def repo_status(path: str | Path, url: str = "") -> RepoInfo:
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Репозиторий не найден: {root}")
    branch = ""
    code, out = _git(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=30)
    if code == 0 and out:
        branch = out.splitlines()[0].strip()
    files = _list_files(root)
    return RepoInfo(name=root.name, path=str(root), url=url, branch=branch, files=files)


def write_repo_profile(info: RepoInfo) -> Path:
    path = Path(info.path) / ".vortex_project.json"
    path.write_text(json.dumps(info.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def scan_context(path: str | Path, limit: int = 40) -> dict[str, object]:
    info = repo_status(path)
    selected = info.files[:limit]
    context = {
        "project": info.name,
        "path": info.path,
        "branch": info.branch,
        "files": selected,
        "updated_at": time.time(),
    }
    (Path(info.path) / ".vortex_context.json").write_text(
        json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return context


def pull_repo(path: str | Path) -> str:
    root = Path(path).expanduser().resolve()
    code, out = _git(root, ["pull", "--ff-only"], timeout=300)
    if code != 0:
        raise RuntimeError(out[-800:] or "git pull failed")
    return out


def install_dependencies(path: str | Path) -> str:
    root = Path(path).expanduser().resolve()
    if (root / "requirements.txt").is_file():
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", "requirements.txt"]
    elif (root / "package.json").is_file() and shutil.which("npm"):
        cmd = ["npm", "install"]
    elif (root / "pyproject.toml").is_file():
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-e", "."]
    else:
        raise RuntimeError("Не найден requirements.txt / pyproject.toml / package.json.")
    try:
        result = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=1800, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(str(exc)) from exc
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout)[-1000:])
    return "dependencies installed"


def detect_tests(path: str | Path) -> str:
    root = Path(path).expanduser().resolve()
    if (root / "pytest.ini").is_file() or (root / "tests").is_dir() or any(root.glob("test_*.py")):
        return "pytest"
    if (root / "package.json").is_file():
        return "npm"
    if (root / "Cargo.toml").is_file():
        return "cargo"
    return ""


def run_tests(path: str | Path) -> str:
    root = Path(path).expanduser().resolve()
    kind = detect_tests(root)
    if kind == "pytest":
        cmd = [sys.executable, "-m", "pytest", "-q"]
    elif kind == "npm":
        cmd = ["npm", "test", "--", "--runInBand"]
    elif kind == "cargo":
        cmd = ["cargo", "test"]
    else:
        raise RuntimeError("Не удалось определить тестовый раннер.")
    try:
        result = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=900, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(str(exc)) from exc
    return ((result.stdout or "") + (result.stderr or ""))[-4000:]


def open_folder(path: str | Path) -> bool:
    root = Path(path).expanduser().resolve()
    opener = "xdg-open" if shutil.which("xdg-open") else ("open" if shutil.which("open") else None)
    if not opener or not root.exists():
        return False
    subprocess.Popen([opener, str(root)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True
