"""Filesystem layout for the VortexCode AI Model Center.

All mutable state (registry, download metadata, notebooks, Colab runs, logs)
lives under ``.vortex_memory/model_center`` so it is ignored by Git. Model
weights default to a user-level directory because GGUF files are large and
must never be committed to a repository.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from vortexcode import REPO_ROOT


def _writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".vortex_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _fallback_root(name: str) -> Path:
    candidate = Path(tempfile.gettempdir()) / name
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate
    except OSError:
        return Path.cwd()


def data_dir() -> Path:
    """Return a writable state directory for the AI Model Center."""

    override = os.environ.get("VORTEX_MODEL_CENTER_DIR", "").strip()
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(REPO_ROOT / ".vortex_memory" / "model_center")
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        candidates.append(Path(xdg) / "vortexcode" / "model_center")
    candidates.append(Path.home() / ".local" / "share" / "vortexcode" / "model_center")
    for candidate in candidates:
        try:
            root = candidate.resolve()
        except OSError:
            continue
        if _writable(root):
            return root
    fallback = _fallback_root("vortexcode-model-center")
    _writable(fallback)
    return fallback


def default_models_dir() -> Path:
    """Return a writable location for downloaded model weights.

    A read-only home directory (common on managed machines) must not break the
    Model Center: candidates are probed in order and the workspace state
    directory / temp directory is used as a fallback.
    """

    override = os.environ.get("VORTEX_MODELS_DIR", "").strip()
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser())
    candidates.extend(
        [
            Path.home() / ".vortexcode" / "models",
            Path.home() / ".local" / "share" / "vortexcode" / "models",
            data_dir() / "models",
            Path(tempfile.gettempdir()) / "vortexcode-models",
        ]
    )
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if _writable(resolved):
            return resolved
    fallback = _fallback_root("vortexcode-models")
    _writable(fallback)
    return fallback


def ensure_writable_dir(path: Path, fallback: Path | None = None) -> Path:
    """Return *path* if writable, otherwise a guaranteed writable fallback."""

    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        resolved = Path(path).expanduser()
    if _writable(resolved):
        return resolved
    target = fallback or default_models_dir()
    try:
        target = Path(target).expanduser().resolve()
    except OSError:
        pass
    if target != resolved and _writable(target):
        return target
    fallback_root = _fallback_root("vortexcode-models")
    _writable(fallback_root)
    return fallback_root


def settings_file() -> Path:
    return data_dir() / "settings.json"


def registry_file() -> Path:
    return data_dir() / "registry.json"


def events_file() -> Path:
    return data_dir() / "events.json"


def download_state_file() -> Path:
    return data_dir() / "downloads.json"


def test_history_file() -> Path:
    return data_dir() / "test_history.jsonl"


def downloads_dir(models_dir: Path | None = None) -> Path:
    base = (models_dir or default_models_dir()) / "downloads"
    base.mkdir(parents=True, exist_ok=True)
    return base


def colab_dir() -> Path:
    path = data_dir() / "colab"
    path.mkdir(parents=True, exist_ok=True)
    return path


def notebooks_dir() -> Path:
    path = data_dir() / "notebooks"
    path.mkdir(parents=True, exist_ok=True)
    return path


def runtime_dir() -> Path:
    path = data_dir() / "runtime"
    path.mkdir(parents=True, exist_ok=True)
    return path


def logs_dir() -> Path:
    path = data_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def secrets_file() -> Path:
    return data_dir() / "secrets.json"


def is_inside(path: Path, root: Path) -> bool:
    """Return True when *path* is inside *root* after symlink resolution."""

    try:
        resolved = path.resolve()
        base = root.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved == base or base in resolved.parents
