"""User-defined OpenAI-compatible providers (OpenRouter, DeepSeek, OpenAI, local, etc.)."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from vortexcode.bridge.free_llm_router import mask_api_key

from . import paths
from .providers import APIKeyManager
from .registry import RegisteredModel


@dataclass
class CustomProvider:
    id: str
    name: str
    base_url: str
    model: str
    context_window: int = 32768
    max_tokens: int = 4096
    created_at: float = field(default_factory=time.time)
    last_test: dict[str, Any] = field(default_factory=dict)
    has_key: bool = False

    @property
    def endpoint(self) -> str:
        base = self.base_url.strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return base + "/chat/completions"
        if "/v1/" in base:
            return base + "/chat/completions"
        return base + "/v1/chat/completions"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["endpoint"] = self.endpoint
        data["model_masked"] = self.model
        return data


def _validate_url(base_url: str) -> str:
    parsed = urlparse((base_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Base URL должен начинаться с http:// или https://")
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return base_url.rstrip("/")
    if parsed.scheme != "https":
        raise ValueError("Внешний провайдер должен использовать HTTPS.")
    return base_url.rstrip("/")


class CustomProviderManager:
    def __init__(self, key_manager: APIKeyManager, state_file: Path | None = None) -> None:
        self.key_manager = key_manager
        self.state_file = state_file or (paths.data_dir() / "custom_providers.json")
        self._lock = threading.RLock()
        self._providers: dict[str, CustomProvider] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for item in raw.get("providers", []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            try:
                provider = CustomProvider(
                    **{k: v for k, v in item.items() if k in CustomProvider.__dataclass_fields__}
                )
            except TypeError:
                continue
            provider.has_key = bool(self.key_manager.get_key(self._key_ref(provider.id)))
            self._providers[provider.id] = provider

    def _save(self) -> None:
        try:
            payload = {"updated_at": time.time(), "providers": [p.to_dict() for p in self._providers.values()]}
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    @staticmethod
    def _key_ref(provider_id: str) -> str:
        return f"custom-{provider_id}"

    def add(
        self,
        name: str,
        base_url: str,
        model: str,
        api_key: str = "",
        context_window: int = 32768,
        max_tokens: int = 4096,
    ) -> CustomProvider:
        name = (name or "").strip()
        model = (model or "").strip()
        if not name or not model:
            raise ValueError("Нужны название провайдера и ID модели.")
        base_url = _validate_url(base_url)
        provider = CustomProvider(
            id=uuid.uuid4().hex[:8],
            name=name[:80],
            base_url=base_url,
            model=model[:160],
            context_window=max(2048, min(int(context_window or 32768), 2_000_000)),
            max_tokens=max(1, min(int(max_tokens or 4096), 65536)),
        )
        key = (api_key or "").strip()
        if key:
            if len(key) < 8:
                raise ValueError("API-ключ слишком короткий.")
            self.key_manager.store.set(self._key_ref(provider.id), key)
            provider.has_key = True
        with self._lock:
            self._providers[provider.id] = provider
            self._save()
        return provider

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = []
            for provider in sorted(self._providers.values(), key=lambda p: p.created_at, reverse=True):
                key = self.key_manager.get_key(self._key_ref(provider.id))
                item = provider.to_dict()
                item["has_key"] = bool(key)
                item["key_masked"] = mask_api_key(key) if key else ""
                item["status"] = "ready" if (key or provider.base_url.startswith(("http://127.", "http://localhost"))) else "needs_key"
                rows.append(item)
            return rows

    def get(self, provider_id: str) -> CustomProvider | None:
        with self._lock:
            return self._providers.get(provider_id)

    def set_key(self, provider_id: str, key: str) -> dict[str, Any]:
        provider = self.get(provider_id)
        if provider is None:
            raise ValueError("Провайдер не найден.")
        clean = (key or "").strip()
        if len(clean) < 8:
            raise ValueError("API-ключ слишком короткий.")
        self.key_manager.store.set(self._key_ref(provider.id), clean)
        with self._lock:
            provider.has_key = True
            provider.last_test = {}
            self._save()
        return {"ok": True, "provider": provider.to_dict()}

    def remove(self, provider_id: str) -> bool:
        with self._lock:
            existed = self._providers.pop(provider_id, None) is not None
            if existed:
                self.key_manager.store.delete(self._key_ref(provider_id))
                self._save()
            return existed

    def to_registered(self, provider: CustomProvider) -> RegisteredModel:
        key = self.key_manager.get_key(self._key_ref(provider.id))
        return RegisteredModel(
            id=f"custom:{provider.id}",
            name=f"{provider.name}: {provider.model}",
            source="cloud",
            provider=provider.name,
            model_name=provider.model,
            context_window=provider.context_window,
            capabilities=["chat", "coding", "custom-provider"],
            status="installed",
            availability="unknown",
            config={
                "endpoint": provider.endpoint,
                "env_key": self._key_ref(provider.id),
                "auth_optional": not bool(key),
                "custom_provider_id": provider.id,
                "node_id": f"custom:{provider.id}",
                "provider": provider.name,
                "max_tokens": provider.max_tokens,
            },
        )

    def test(self, provider_id: str, timeout: float = 30.0) -> dict[str, Any]:
        from .providers import CloudAPIProvider

        provider = self.get(provider_id)
        if provider is None:
            return {"ok": False, "error": "Провайдер не найден."}
        key = self.key_manager.get_key(self._key_ref(provider.id))
        if not key and not provider.base_url.startswith(("http://127.", "http://localhost")):
            return {"ok": False, "error": "Нужен API-ключ.", "scope": "key"}
        client = CloudAPIProvider(
            f"custom:{provider.id}",
            provider.name,
            endpoint=provider.endpoint,
            model_name=provider.model,
            api_key=key,
            auth_optional=not bool(key),
            timeout=timeout,
        )
        result = client.test()
        with self._lock:
            provider.last_test = result
            provider.has_key = bool(key)
            self._save()
        return result

    def as_registered_models(self) -> list[RegisteredModel]:
        with self._lock:
            return [self.to_registered(p) for p in self._providers.values()]
