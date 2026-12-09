"""Safe reset/clean command for VortexCode runtime state, caches and projects."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from vortexcode import REPO_ROOT


@dataclass
class CleanupItem:
    path: Path
    reason: str
    exists: bool = False
    bytes: int = 0


@dataclass
class CleanupReport:
    items: list[CleanupItem] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(item.bytes for item in self.items if item.exists)

    def to_dict(self) -> dict[str, object]:
        return {
            "items": [
                {"path": str(i.path), "reason": i.reason, "exists": i.exists, "bytes": i.bytes}
                for i in self.items
            ],
            "removed": self.removed,
            "errors": self.errors,
            "total_bytes": self.total_bytes,
        }


def _size(path: Path) -> int:
    try:
        if path.is_symlink() or path.is_file():
            return path.stat().st_size
        total = 0
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _guard(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    forbidden = {Path("/"), Path.home().resolve(), REPO_ROOT.resolve()}
    return resolved not in forbidden and len(resolved.parts) >= 3


def _delete(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=False)


def _repo_caches(root: Path) -> list[CleanupItem]:
    items: list[CleanupItem] = []
    skip_parts = {".git", ".venv", ".vortex_memory", ".vortex_attachments", ".vortex_verify", "trajectories"}
    for name in ("__pycache__", ".pytest_cache", ".ruff_cache"):
        for path in root.rglob(name):
            if skip_parts & set(path.parts):
                continue
            items.append(CleanupItem(path, "python/test cache", path.exists(), _size(path)))
    for name in (".vortex_memory", ".vortex_attachments", ".vortex_verify", "trajectories"):
        path = root / name
        items.append(CleanupItem(path, "runtime state", path.exists(), _size(path)))
    return items


def _models_dir() -> Path | None:
    env = os.environ.get("VORTEX_MODELS_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    try:
        from vortexcode.model_center.settings import SettingsStore

        return SettingsStore().load().resolve_models_dir()
    except Exception:
        return None


def _projects_dir() -> Path:
    env = os.environ.get("VORTEX_PROJECTS_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    for name in ("Рабочий стол", "Desktop"):
        desktop = Path.home() / name
        if desktop.is_dir():
            return desktop / "VortexProjects"
    return Path.home() / "Desktop" / "VortexProjects"


def _desktop() -> Path:
    for name in ("Рабочий стол", "Desktop"):
        path = Path.home() / name
        if path.is_dir():
            return path
    return Path.home() / "Desktop"


def collect_targets(
    *,
    include_all: bool = False,
    include_models: bool = False,
    include_projects: bool = False,
    include_venv: bool = False,
    root: Path | None = None,
) -> list[CleanupItem]:
    root = (root or REPO_ROOT).resolve()
    items = _repo_caches(root)
    if include_models or include_all:
        models = _models_dir()
        if models is not None:
            items.append(CleanupItem(models, "downloaded models", models.exists(), _size(models)))
    if include_projects or include_all:
        projects = _projects_dir()
        items.append(CleanupItem(projects, "generated projects", projects.exists(), _size(projects)))
        desktop = _desktop()
        if desktop.is_dir():
            for shortcut in desktop.glob("*.desktop"):
                try:
                    text = shortcut.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if "VortexCode project launcher" in text or str(projects) in text:
                    items.append(CleanupItem(shortcut, "project shortcut", True, _size(shortcut)))
            for link in desktop.iterdir():
                if link.is_symlink():
                    try:
                        target = link.resolve()
                    except OSError:
                        continue
                    if projects in target.parents or target == projects:
                        items.append(CleanupItem(link, "project folder link", True, _size(link)))
    if include_venv:
        venv = root / ".venv"
        items.append(CleanupItem(venv, "virtual environment", venv.exists(), _size(venv)))
    unique: dict[str, CleanupItem] = {}
    for item in items:
        unique[str(item.path)] = item
    return sorted(unique.values(), key=lambda i: str(i.path))


def clean_vortex(
    *,
    include_all: bool = False,
    include_models: bool = False,
    include_projects: bool = False,
    include_venv: bool = False,
    dry_run: bool = True,
    root: Path | None = None,
) -> CleanupReport:
    report = CleanupReport()
    for item in collect_targets(
        include_all=include_all,
        include_models=include_models,
        include_projects=include_projects,
        include_venv=include_venv,
        root=root,
    ):
        report.items.append(item)
        if not item.exists:
            continue
        if dry_run:
            continue
        if not _guard(item.path):
            report.errors.append(f"Заблокировано: {item.path}")
            continue
        try:
            _delete(item.path)
            report.removed.append(str(item.path))
        except Exception as exc:
            report.errors.append(f"{item.path}: {exc}")
    return report
