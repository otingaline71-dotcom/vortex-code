"""Persistent user settings for the AI Model Center.

Settings are stored as JSON, written atomically, and never overwritten
silently: unknown keys are preserved so future versions can evolve without
destroying user configuration.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import paths


@dataclass
class GenerationSettings:
    temperature: float = 0.2
    top_p: float = 0.9
    max_tokens: int = 8192
    repeat_penalty: float = 1.1
    num_ctx: int = 8192
    reasoning_level: str = "medium"

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "GenerationSettings":
        raw = raw or {}
        level = str(raw.get("reasoning_level", cls.reasoning_level)).lower()
        if level not in ("off", "low", "medium", "high"):
            level = "medium"
        max_tokens = int(raw.get("max_tokens", cls.max_tokens))
        # Legacy installs persisted 2048 as the default. That truncates long
        # code writes mid-line, so migrate small values up to the code-safe
        # default while keeping any explicitly larger setting.
        if max_tokens < 4096:
            max_tokens = cls.max_tokens
        return cls(
            temperature=float(raw.get("temperature", cls.temperature)),
            top_p=float(raw.get("top_p", cls.top_p)),
            max_tokens=max_tokens,
            repeat_penalty=float(raw.get("repeat_penalty", cls.repeat_penalty)),
            num_ctx=int(raw.get("num_ctx", cls.num_ctx)),
            reasoning_level=level,
        )


@dataclass
class CenterSettings:
    models_dir: str = ""
    max_download_gb: float = 200.0
    local_backend: str = "auto"
    preferred_quant: str = "Q4_K_M"
    ram_limit_gb: float = 0.0
    vram_limit_gb: float = 0.0
    gpu_layers: int = -1
    default_model_id: str = ""
    default_cloud_model_id: str = ""
    fallback_model_id: str = ""
    colab_device: str = "auto"
    colab_session_name: str = "vortex"
    colab_timeout_seconds: int = 3600
    notebook_policy: str = "confirm"
    auto_recovery: bool = True
    auto_start_local: bool = True
    llama_server_port: int = 0
    generation: GenerationSettings = field(default_factory=GenerationSettings)
    extra: dict[str, Any] = field(default_factory=dict)

    def resolve_models_dir(self) -> Path:
        raw = (self.models_dir or "").strip()
        if raw:
            return paths.ensure_writable_dir(Path(raw).expanduser(), fallback=paths.default_models_dir())
        return paths.ensure_writable_dir(paths.default_models_dir())

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["generation"] = asdict(self.generation)
        data.update(self.extra)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "CenterSettings":
        raw = dict(raw or {})
        known = {
            "models_dir",
            "max_download_gb",
            "local_backend",
            "preferred_quant",
            "ram_limit_gb",
            "vram_limit_gb",
            "gpu_layers",
            "default_model_id",
            "default_cloud_model_id",
            "fallback_model_id",
            "colab_device",
            "colab_session_name",
            "colab_timeout_seconds",
            "notebook_policy",
            "auto_recovery",
            "auto_start_local",
            "llama_server_port",
        }
        generation_raw = raw.pop("generation", None)
        extra = {k: v for k, v in raw.items() if k not in known}
        kwargs: dict[str, Any] = {k: raw[k] for k in known if k in raw}
        settings = cls(**kwargs)
        settings.generation = GenerationSettings.from_dict(generation_raw)
        settings.extra = extra
        return settings


class SettingsStore:
    """Load/save :class:`CenterSettings` with atomic writes and change guards."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or paths.settings_file()
        self._settings: CenterSettings | None = None
        self._mtime: float | None = None

    def load(self) -> CenterSettings:
        try:
            stat = self.path.stat()
        except OSError:
            stat = None
        if self._settings is not None and stat is not None and self._mtime == stat.st_mtime:
            return self._settings
        raw: dict[str, Any] = {}
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
        self._settings = CenterSettings.from_dict(raw)
        self._mtime = stat.st_mtime if stat else None
        return self._settings

    def save(self, settings: CenterSettings) -> CenterSettings:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(settings.to_dict(), ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(prefix=".settings-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, self.path)
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        self._settings = settings
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            self._mtime = None
        return settings

    def update(self, patch: dict[str, Any]) -> CenterSettings:
        current = self.load()
        data = current.to_dict()
        generation_patch = patch.pop("generation", None) if isinstance(patch, dict) else None
        for key, value in (patch or {}).items():
            if key in {"models_dir", "local_backend", "preferred_quant", "colab_device", "notebook_policy",
                       "default_model_id", "default_cloud_model_id", "fallback_model_id", "colab_session_name"}:
                data[key] = str(value or "")
            elif key in {"max_download_gb", "ram_limit_gb", "vram_limit_gb"}:
                data[key] = max(0.0, float(value))
            elif key in {"gpu_layers", "colab_timeout_seconds", "llama_server_port"}:
                data[key] = int(value)
            elif key in {"auto_recovery", "auto_start_local"}:
                data[key] = bool(value)
            elif key == "generation" and isinstance(value, dict):
                data["generation"] = {**data.get("generation", {}), **value}
            else:
                data[key] = value
        if isinstance(generation_patch, dict):
            data["generation"] = {**data.get("generation", {}), **generation_patch}
        merged = CenterSettings.from_dict(data)
        return self.save(merged)
