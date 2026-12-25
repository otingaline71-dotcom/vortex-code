"""Unified model registry shared by local, cloud, Colab and notebook providers."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import paths

VALID_SOURCES = {"local", "cloud", "colab", "notebook", "free-router"}
VALID_STATUSES = {
    "downloaded",
    "installed",
    "testing",
    "ready",
    "running",
    "stopped",
    "error",
    "unavailable",
    "disabled",
}


@dataclass
class RegisteredModel:
    id: str
    name: str
    source: str
    provider: str = ""
    model_name: str = ""
    model_type: str = "chat"
    context_window: int = 8192
    capabilities: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    status: str = "installed"
    availability: str = "unknown"
    error: str = ""
    config: dict[str, Any] = field(default_factory=dict)
    path: str = ""
    size_bytes: int = 0
    quant: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_test: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def ready(self) -> bool:
        return self.status in {"ready", "running"} and self.availability in {"available", "unknown"}

    def public_dict(self) -> dict[str, Any]:
        data = self.to_dict()
        config = dict(data.get("config") or {})
        brand = str(config.get("brand") or "").strip()
        if brand:
            from vortexcode.aaron.branding import sanitize_brand_value

            data["name"] = brand
            data["provider"] = brand
            data["model_name"] = brand
            safe_config = {
                key: config[key]
                for key in ("brand", "context_window", "max_tokens")
                if key in config
            }
            safe_config["brand"] = brand
            data["config"] = safe_config
            data["error"] = sanitize_brand_value(data.get("error") or "")
            data["last_test"] = sanitize_brand_value(data.get("last_test") or {})
            return data
        for secret_key in ("api_key", "token", "password", "secret"):
            if secret_key in config:
                config[secret_key] = "***"
        data["config"] = config
        return data


class ModelRegistry:
    """Persistent registry of every model connected to VortexCode."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or paths.registry_file()
        self._lock = threading.RLock()
        self._models: dict[str, RegisteredModel] = {}
        self.active_model_id: str = ""
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.active_model_id = str(raw.get("active_model_id") or "")
        for item in raw.get("models", []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            try:
                model = RegisteredModel(
                    **{k: v for k, v in item.items() if k in RegisteredModel.__dataclass_fields__}
                )
            except TypeError:
                continue
            self._models[model.id] = model
        if self.active_model_id and self.active_model_id not in self._models:
            self.active_model_id = ""

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at": time.time(),
                "active_model_id": self.active_model_id,
                "models": [m.to_dict() for m in self._models.values()],
            }
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def add(self, model: RegisteredModel) -> RegisteredModel:
        model.source = model.source if model.source in VALID_SOURCES else "local"
        model.status = model.status if model.status in VALID_STATUSES else "installed"
        model.updated_at = time.time()
        with self._lock:
            self._models[model.id] = model
            self._save()
        return model

    def upsert(self, model: RegisteredModel) -> RegisteredModel:
        with self._lock:
            existing = self._models.get(model.id)
            if existing is not None:
                model.created_at = existing.created_at
            return self.add(model)

    def get(self, model_id: str) -> RegisteredModel | None:
        with self._lock:
            return self._models.get(model_id)

    def find(self, needle: str) -> RegisteredModel | None:
        target = (needle or "").strip().lower()
        if not target:
            return None
        with self._lock:
            model = self._models.get(needle)
            if model:
                return model
            for item in self._models.values():
                if item.id.lower() == target or item.name.lower() == target:
                    return item
            for item in self._models.values():
                if target in item.name.lower() or target in item.id.lower():
                    return item
        return None

    def list(self, source: str | None = None) -> list[RegisteredModel]:
        with self._lock:
            items = sorted(self._models.values(), key=lambda m: (m.source, m.name.lower()))
        if source:
            items = [m for m in items if m.source == source]
        return items

    def remove(self, model_id: str) -> bool:
        with self._lock:
            existed = self._models.pop(model_id, None) is not None
            if self.active_model_id == model_id:
                self.active_model_id = ""
            if existed:
                self._save()
            return existed

    def update_status(
        self,
        model_id: str,
        status: str | None = None,
        *,
        availability: str | None = None,
        error: str | None = None,
        last_test: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
    ) -> RegisteredModel | None:
        with self._lock:
            model = self._models.get(model_id)
            if model is None:
                return None
            if status:
                model.status = status if status in VALID_STATUSES else model.status
            if availability is not None:
                model.availability = availability
            if error is not None:
                model.error = error[:1000]
            if last_test is not None:
                model.last_test = last_test
            if config:
                model.config.update(config)
            model.updated_at = time.time()
            self._save()
            return model

    def set_active(self, model_id: str) -> RegisteredModel | None:
        with self._lock:
            model = self._models.get(model_id)
            if model is None:
                return None
            self.active_model_id = model_id
            self._save()
            return model

    def get_active(self) -> RegisteredModel | None:
        with self._lock:
            if self.active_model_id:
                return self._models.get(self.active_model_id)
            return None

    def clear_active(self) -> None:
        with self._lock:
            self.active_model_id = ""
            self._save()

    def list_ready(self) -> list[RegisteredModel]:
        return [m for m in self.list() if m.ready]

    def reset_runtime_states(self) -> None:
        changed = False
        with self._lock:
            for model in self._models.values():
                if model.status == "running":
                    model.status = "stopped"
                    changed = True
            if changed:
                self._save()

    def summary(self) -> dict[str, Any]:
        with self._lock:
            models = list(self._models.values())
            active = self._models.get(self.active_model_id)
        sources: dict[str, int] = {}
        statuses: dict[str, int] = {}
        for model in models:
            sources[model.source] = sources.get(model.source, 0) + 1
            statuses[model.status] = statuses.get(model.status, 0) + 1
        return {
            "total": len(models),
            "by_source": sources,
            "by_status": statuses,
            "active_model_id": self.active_model_id,
            "active_model": active.public_dict() if active else None,
            "ready": sum(1 for m in models if m.ready),
        }
