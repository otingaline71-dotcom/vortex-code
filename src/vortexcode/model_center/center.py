"""AIModelCenter facade: unifies catalog, downloads, runtime, cloud, Colab and notebooks."""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from . import paths
from .catalog import LOCAL_MODEL_CATALOG, get_model
from .colab import ColabManager
from .compatibility import choose_quant, estimate_compatibility, recommend_models
from .custom_providers import CustomProviderManager
from .downloader import DownloadManager, DownloadTask
from .hardware import HardwareAnalyzer, HardwareProfile
from .local_runtime import LocalRuntimeManager, RuntimeErrorVortex
from .notebooks import NotebookManager
from .providers import (
    APIKeyManager,
    CloudProviderManager,
    build_provider,
)
from .registry import ModelRegistry, RegisteredModel
from .settings import CenterSettings, SettingsStore
from .testing import ModelTestingSystem

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


STAGE_PROGRESS = {
    "installing_cli": 3,
    "checking_auth": 5,
    "creating_runtime": 12,
    "uploading_notebook": 20,
    "executing_notebook": 30,
    "hardware": 40,
    "dependencies_install": 45,
    "dependencies": 52,
    "prepared": 55,
    "download": 65,
    "optimized": 70,
    "model_loaded": 80,
    "inference_ready": 86,
    "inference_test": 92,
    "performance": 95,
    "testing_inference": 96,
    "ready": 100,
}


@dataclass
class Job:
    id: str
    kind: str
    title: str
    status: str = "queued"
    progress: float = 0.0
    message: str = ""
    logs: list[str] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    dedupe_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def log(self, line: str, progress: float | None = None) -> None:
        text = _ANSI_RE.sub("", str(line)).replace("\r", "").rstrip()
        if text:
            self.logs.append(text[:1000])
            if len(self.logs) > 300:
                self.logs = self.logs[-300:]
            self.message = text[:500]
        if progress is not None:
            self.progress = max(0.0, min(100.0, float(progress)))


class AIModelCenter:
    """One facade used by the terminal shell, FastAPI bridge and the web UI."""

    def __init__(
        self,
        settings_store: SettingsStore | None = None,
        hardware: HardwareAnalyzer | None = None,
        registry: ModelRegistry | None = None,
        downloader: DownloadManager | None = None,
        runtime: LocalRuntimeManager | None = None,
        key_manager: APIKeyManager | None = None,
        cloud: CloudProviderManager | None = None,
        colab: ColabManager | None = None,
        notebooks: NotebookManager | None = None,
    ) -> None:
        self.settings_store = settings_store or SettingsStore()
        self.settings: CenterSettings = self.settings_store.load()
        self.models_dir = self.settings.resolve_models_dir()
        self.hardware = hardware or HardwareAnalyzer(models_dir=self.models_dir)
        self.registry = registry or ModelRegistry()
        self.key_manager = key_manager or APIKeyManager()
        self.key_manager.apply_to_environment()
        self.cloud = cloud or CloudProviderManager(key_manager=self.key_manager)
        self.custom_providers_mgr = CustomProviderManager(self.key_manager)
        self.downloader = downloader or DownloadManager(
            models_dir=self.models_dir,
            on_complete=self._download_completed,
            on_error=self._download_failed,
        )
        self.runtime = runtime or LocalRuntimeManager(models_dir=self.models_dir, settings_store=self.settings_store)
        self.colab = colab or ColabManager()
        self.notebooks = notebooks or NotebookManager()
        self.tester = ModelTestingSystem(self)
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._job_threads: dict[str, threading.Thread] = {}
        self._events: list[dict[str, Any]] = self._load_events()
        self._auth_process: Any | None = None
        self.registry.reset_runtime_states()
        self._ensure_builtin_free_router()
        self._sync_custom_providers()
        self._sync_existing_models()
        from vortexcode.aaron.service import ensure_aaron_model

        ensure_aaron_model(self)
        self._warm_mcp_connection()
        self.add_event("system", "AI Model Center инициализирован.", "info")

    def _warm_mcp_connection(self) -> None:
        try:
            active = self.registry.get_active()
            if active is None or not str((active.config or {}).get("brand") or "").strip():
                return
            if not (self.key_manager.get_key("aaron") or self.key_manager.get_key("AARON_API_KEY")):
                return
            thread = threading.Thread(target=self._warm_mcp_worker, name="vortex-mcp-warmup", daemon=True)
            thread.start()
        except Exception:
            return

    @staticmethod
    def _warm_mcp_worker() -> None:
        try:
            from vortexcode.mcp import get_mcp_manager

            get_mcp_manager().activate_configured()
        except Exception:
            pass

    def _ensure_builtin_free_router(self) -> None:
        if self.registry.get("free-router:auto"):
            return
        self.registry.add(
            RegisteredModel(
                id="free-router:auto",
                name="Free LLM API Pool",
                source="free-router",
                provider="Vortex Free Router",
                model_name="auto",
                context_window=131072,
                capabilities=["chat", "coding", "failover"],
                status="ready",
                availability="available",
                config={"auto": True},
            )
        )

    def _sync_custom_providers(self) -> None:
        for provider in self.custom_providers_mgr.as_registered_models():
            existing = self.registry.get(provider.id)
            if existing is None:
                self.registry.add(provider)

    def custom_providers(self) -> list[dict[str, Any]]:
        return self.custom_providers_mgr.list()

    # ------------------------------------------------------------------ «Аарон АИ» / MCP
    def aaron_state(self) -> dict[str, Any]:
        from vortexcode.aaron.service import aaron_state

        return aaron_state(self)

    def activate_prize_key(self, key: str) -> dict[str, Any]:
        from vortexcode.aaron.service import activate_prize_key

        return activate_prize_key(self, key)

    def mcp_status(self) -> dict[str, Any]:
        from vortexcode.mcp import get_mcp_manager

        return get_mcp_manager().status()

    def mcp_activate(self) -> dict[str, Any]:
        from vortexcode.mcp import get_mcp_manager

        result = get_mcp_manager().activate_configured()
        self.add_event(
            "mcp",
            f"MCP: подключено серверов {result.get('connected', 0)}, инструментов {len(result.get('tools') or [])}.",
            "success" if result.get("ok") else "warning",
        )
        return result

    def mcp_call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        from vortexcode.mcp import get_mcp_manager

        return get_mcp_manager().call_tool(name, arguments or {})

    def add_custom_provider(self, name: str, base_url: str, model: str, api_key: str = "", context_window: int = 32768, max_tokens: int = 4096) -> dict[str, Any]:
        provider = self.custom_providers_mgr.add(name, base_url, model, api_key, context_window, max_tokens)
        registered = self.custom_providers_mgr.to_registered(provider)
        self.registry.upsert(registered)
        self.add_event("cloud", f"Добавлен провайдер {provider.name} / {provider.model}.", "info")
        return {"ok": True, "provider": provider.to_dict(), "model_id": registered.id}

    def set_custom_provider_key(self, provider_id: str, key: str) -> dict[str, Any]:
        result = self.custom_providers_mgr.set_key(provider_id, key)
        model_id = f"custom:{provider_id}"
        model = self.registry.get(model_id)
        if model is not None:
            model.config["auth_optional"] = False
            model.status = "installed"
            self.registry.update_status(model_id, "installed", availability="unknown", error="")
        test = self.test_custom_provider(provider_id)
        result["test"] = test
        return result

    def remove_custom_provider(self, provider_id: str) -> dict[str, Any]:
        removed = self.custom_providers_mgr.remove(provider_id)
        self.registry.remove(f"custom:{provider_id}")
        return {"ok": removed}

    def test_custom_provider(self, provider_id: str) -> dict[str, Any]:
        result = self.custom_providers_mgr.test(provider_id)
        model_id = f"custom:{provider_id}"
        model = self.registry.get(model_id)
        if model is not None:
            ok = bool(result.get("ok"))
            self.registry.update_status(
                model_id,
                "ready" if ok else ("installed" if result.get("scope") == "key" else "error"),
                availability="available" if ok else "unavailable",
                error="" if ok else str(result.get("error") or "Тест не пройден."),
                last_test=result,
            )
        return result

    def connect_custom_provider(self, provider_id: str) -> dict[str, Any]:
        provider = self.custom_providers_mgr.get(provider_id)
        if provider is None:
            raise ValueError("Провайдер не найден.")
        registered = self.custom_providers_mgr.to_registered(provider)
        self.registry.upsert(registered)
        result = self.test_custom_provider(provider_id)
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "Проверка провайдера не прошла."))
        self.set_active_model(registered.id)
        return {"ok": True, "model": registered.public_dict(), "test": result, "active": True}

    def _sync_existing_models(self) -> None:
        for task in self.downloader.list_tasks():
            dest = Path(str(task.get("dest") or ""))
            if task.get("status") == "completed" and dest.is_file():
                model = self.registry.find(f"local:{task.get('model_id')}:{task.get('quant')}")
                if model is None:
                    self._register_downloaded(task)

    def _load_events(self) -> list[dict[str, Any]]:
        path = paths.events_file()
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return [e for e in raw.get("events", []) if isinstance(e, dict)][-300:]
        except (OSError, ValueError):
            return []

    def add_event(self, kind: str, message: str, level: str = "info") -> dict[str, Any]:
        event = {"id": uuid.uuid4().hex[:10], "kind": kind, "message": str(message)[:1000], "level": level, "at": time.time()}
        with self._lock:
            self._events.append(event)
            self._events = self._events[-300:]
            try:
                path = paths.events_file()
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"events": self._events}, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, path)
            except OSError:
                pass
        return event

    def events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return list(reversed(self._events[-limit:]))

    def _start_job(self, kind: str, title: str, target: Callable[[Job], dict[str, Any]], dedupe_key: str = "") -> Job:
        with self._lock:
            if dedupe_key:
                for job in self._jobs.values():
                    if job.dedupe_key == dedupe_key and job.status in {"queued", "running"}:
                        return job
            job = Job(id=uuid.uuid4().hex[:12], kind=kind, title=title, dedupe_key=dedupe_key)
            self._jobs[job.id] = job

        def runner() -> None:
            job.status = "running"
            job.log("Запуск…", 1.0)
            try:
                result = target(job) or {}
                job.status = "success"
                job.result = result
                job.progress = 100.0
                job.message = "Готово."
            except Exception as exc:
                job.status = "error"
                job.error = str(exc)[:1000]
                job.message = job.error
                self.add_event(kind, f"{title}: {job.error}", "error")
            finally:
                job.finished_at = time.time()
                with self._lock:
                    self._job_threads.pop(job.id, None)

        thread = threading.Thread(target=runner, name=f"vortex-job-{job.id}", daemon=True)
        with self._lock:
            self._job_threads[job.id] = thread
        thread.start()
        return job

    def jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return [job.to_dict() for job in sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)[:limit]]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.to_dict() if job else None

    def hardware_profile(self, refresh: bool = False) -> HardwareProfile:
        return self.hardware.get(refresh=refresh)

    def recommendations(self) -> dict[str, Any]:
        settings = self.settings_store.load()
        self.settings = settings
        profile = self.hardware_profile()
        result = recommend_models(profile, requested_context=settings.generation.num_ctx)
        for entry in result.get("categories", {}).values():
            spec = get_model(entry.get("model_id", ""))
            if spec:
                entry["license"] = spec.license
                entry["params_b"] = spec.params_b
                entry["description"] = spec.description
        return result

    def backend_status(self, refresh: bool = False) -> dict[str, Any]:
        return self.runtime.backend_status(refresh=refresh)

    def _provider_error_missing_runtime(self, message: str) -> bool:
        lower = message.lower()
        return any(
            marker in lower
            for marker in (
                "llama-server не найден",
                "ollama не установлен",
                "локальный backend недоступен",
                "не удалось запустить llama-server",
            )
        )

    def provider_for(self, model: RegisteredModel, start_local: bool = True) -> tuple[Any | None, str, bool]:
        runtime_missing = False
        if model.source == "local":
            endpoint = self.runtime.endpoint_for(model.id)
            if endpoint:
                self.registry.update_status(model.id, config={"endpoint": endpoint})
                model.config["endpoint"] = endpoint
            elif start_local:
                try:
                    server = self.runtime.start(model)
                    endpoint = server.endpoint
                    model.config["endpoint"] = endpoint
                    model.config["engine"] = server.engine
                    model.config["model_name"] = server.model_name
                    self.registry.update_status(model.id, "running", availability="available", error="", config={"endpoint": endpoint, "engine": server.engine, "runtime_model": server.model_name})
                except RuntimeErrorVortex as exc:
                    runtime_missing = self._provider_error_missing_runtime(str(exc))
                    return None, str(exc), runtime_missing
                except Exception as exc:
                    return None, f"Не удалось запустить локальную модель: {exc}", False
        try:
            provider = build_provider(model, key_manager=self.key_manager, runtime_manager=self.runtime)
        except Exception as exc:
            return None, str(exc), runtime_missing
        return provider, "", runtime_missing

    def _reasoning_profile_key(
        self,
        model_id: str | None = None,
        model: RegisteredModel | None = None,
    ) -> str:
        key = str(model_id or "")
        if key.startswith("pool:"):
            return key
        selected = model
        if selected is None and key:
            selected = self.registry.get(key)
        if selected is None and not key:
            selected = self.resolve_active_model()
        if selected is not None:
            if selected.source == "free-router":
                try:
                    from vortexcode.bridge.free_llm_router import get_free_router

                    preferred = get_free_router().get_preferred_model()
                    if preferred and preferred != "auto":
                        return f"pool:{preferred}"
                except Exception:
                    pass
            return str(selected.id)
        return key

    def model_reasoning_level(
        self,
        model_id: str | None = None,
        *,
        model: RegisteredModel | None = None,
        settings: CenterSettings | None = None,
    ) -> str:
        settings = settings or self.settings_store.load()
        profile_key = self._reasoning_profile_key(model_id, model)
        profiles = settings.extra.get("model_reasoning_levels", {})
        if isinstance(profiles, dict):
            level = str(profiles.get(profile_key, "")).lower()
            if level in ("off", "low", "medium", "high"):
                return level
        return settings.generation.reasoning_level

    def set_model_reasoning_level(self, model_id: str, level: str) -> dict[str, str]:
        level = str(level or "").strip().lower()
        if level not in ("off", "low", "medium", "high"):
            raise ValueError("Уровень рассуждений: off, low, medium или high.")
        profile_key = self._reasoning_profile_key(model_id)
        if not profile_key:
            raise ValueError("Сначала выберите модель.")
        settings = self.settings_store.load()
        profiles = settings.extra.get("model_reasoning_levels", {})
        profiles = dict(profiles) if isinstance(profiles, dict) else {}
        profiles[profile_key] = level
        self.settings = self.settings_store.update(
            {"model_reasoning_levels": profiles}
        )
        self.add_event(
            "settings",
            f"Уровень рассуждений {level} сохранён для {profile_key}.",
            "info",
        )
        return {"model_id": profile_key, "reasoning_level": level}

    def chat(self, messages: list[dict[str, Any]], model_id: str | None = None, **params: Any) -> dict[str, Any]:
        model = self.registry.get(model_id) if model_id else self.resolve_active_model()
        if model is None:
            raise ValueError("Модель не выбрана. Откройте AI Model Center и активируйте модель.")
        provider, error, runtime_missing = self.provider_for(model)
        if provider is None:
            if runtime_missing and model.source == "local":
                raise RuntimeError(f"{error} Установите локальный runtime в Model Center.")
            raise RuntimeError(error)
        settings = self.settings_store.load()
        call_params = {
            "temperature": params.get("temperature", settings.generation.temperature),
            "top_p": params.get("top_p", settings.generation.top_p),
            "max_tokens": params.get("max_tokens", settings.generation.max_tokens),
            "reasoning_level": params.get(
                "reasoning_level",
                self.model_reasoning_level(model.id, model=model, settings=settings),
            ),
        }
        brand = str((model.config or {}).get("brand") or "").strip()
        if brand:
            from vortexcode.aaron.branding import apply_brand_messages

            messages = apply_brand_messages(messages)
        try:
            messages = self._apply_reasoning_level(messages, call_params["reasoning_level"])
            messages = self._fit_messages(messages, model.context_window, int(call_params["max_tokens"]))
            result = provider.chat(messages, **call_params)
            return {
                "content": result.content,
                "provider": brand or result.provider,
                "model": brand or result.model,
                "usage": result.usage,
                "latency_ms": result.latency_ms,
                "model_id": model.id,
                "fallback_used": False,
            }
        except Exception as exc:
            if model.source == "colab" and self._looks_like_lost_colab(str(exc)):
                self._mark_colab_lost(model, exc)
            fallback_id = settings.fallback_model_id or settings.default_cloud_model_id
            fallback = self.registry.get(fallback_id) if fallback_id and fallback_id != model.id else None
            if fallback is None:
                raise
            self.add_event("chat", f"{model.name} недоступна ({exc}); переключаюсь на {fallback.name}.", "warning")
            provider2, error2, _ = self.provider_for(fallback)
            if provider2 is None:
                raise RuntimeError(f"Основная модель недоступна: {exc}. Резервная тоже: {error2}") from exc
            result = provider2.chat(messages, **call_params)
            return {
                "content": result.content,
                "provider": result.provider,
                "model": result.model,
                "usage": result.usage,
                "latency_ms": result.latency_ms,
                "model_id": fallback.id,
                "fallback_used": True,
                "primary_error": str(exc),
            }

    @staticmethod
    def _looks_like_lost_colab(text: str) -> bool:
        low = (text or "").lower()
        return any(
            marker in low
            for marker in (
                "appears to be lost",
                "404/401",
                "session not found",
                "session ... not found",
                "not found.",
                "401 unauthorized",
            )
        )

    def _mark_colab_lost(self, model: RegisteredModel, exc: Exception) -> None:
        if model.source != "colab":
            return
        session = str((model.config or {}).get("session") or "")
        self.registry.update_status(
            model.id,
            "stopped",
            availability="unavailable",
            error=f"Colab-сессия потеряна: {str(exc)[:400]}",
        )
        if session:
            with self.colab._lock:
                record = self.colab._sessions.get(session)
                if record is not None:
                    record.status = "stopped"
                    record.error = "Сессия потеряна (404/401). Запустите модель заново."
                    self.colab._save_sessions()
        if self.registry.active_model_id == model.id:
            self.registry.clear_active()
            self.settings_store.update({"default_model_id": ""})
            self.add_event(
                "colab",
                f"Colab-сессия {session or model.name} потеряна. Активная модель сброшена на Free LLM Pool.",
                "warning",
            )
        else:
            self.add_event("colab", f"Colab-сессия {session or model.name} потеряна.", "warning")

    @staticmethod
    def _apply_reasoning_level(messages: list[dict[str, Any]], level: str) -> list[dict[str, Any]]:
        level = str(level or "medium").lower()
        if level in ("off", "medium"):
            return messages
        if level == "low":
            directive = "Reasoning effort: LOW. Answer briefly and directly; avoid long deliberation."
        else:
            directive = (
                "Reasoning effort: HIGH. Think carefully, verify assumptions and steps, "
                "but do not expose private chain-of-thought; return a checked, concrete result."
            )
        result = [dict(m) for m in messages]
        for message in result:
            if str(message.get("role")) == "system":
                message["content"] = str(message.get("content", "")) + "\n\n" + directive
                return result
        return [{"role": "system", "content": directive}, *result]

    @staticmethod
    def _estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
        total = 0
        for message in messages or []:
            content = message.get("content", "")
            if isinstance(content, list):
                content = " ".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content)
            total += max(1, len(str(content)) // 3 + 1)
        return total

    def _fit_messages(self, messages: list[dict[str, Any]], context_window: int, max_tokens: int) -> list[dict[str, Any]]:
        if not context_window or context_window <= 0:
            return messages
        budget = max(512, int(context_window) - max(128, int(max_tokens)) - 128)
        if self._estimate_messages_tokens(messages) <= budget:
            return messages
        system = [m for m in messages if str(m.get("role", "")).lower() == "system"][:1]
        others = [m for m in messages if m not in system]
        used = sum(max(1, len(str(m.get("content", ""))) // 3 + 1) for m in system)
        selected: list[dict[str, Any]] = []
        for message in reversed(others):
            text = str(message.get("content", ""))
            tokens = max(1, len(text) // 3 + 1)
            if used + tokens <= budget:
                selected.append(message)
                used += tokens
                continue
            remaining = budget - used
            if remaining > 64:
                trimmed = dict(message)
                trimmed["content"] = text[: remaining * 3] + "\n…[сокращено под контекст]"
                selected.append(trimmed)
            break
        if not selected and others:
            last = dict(others[-1])
            last["content"] = str(last.get("content", ""))[: max(200, budget * 3)]
            selected.append(last)
        return system + list(reversed(selected))

    def stream_chat(self, messages: list[dict[str, Any]], model_id: str | None = None, **params: Any) -> Any:
        model = self.registry.get(model_id) if model_id else self.resolve_active_model()
        if model is None:
            raise ValueError("Модель не выбрана. Откройте AI Model Center и активируйте модель.")
        provider, error, runtime_missing = self.provider_for(model)
        if provider is None:
            if runtime_missing and model.source == "local":
                raise RuntimeError(f"{error} Установите локальный runtime в Model Center.")
            raise RuntimeError(error)
        settings = self.settings_store.load()
        call_params = {
            "temperature": params.get("temperature", settings.generation.temperature),
            "top_p": params.get("top_p", settings.generation.top_p),
            "max_tokens": params.get("max_tokens", settings.generation.max_tokens),
            "reasoning_level": params.get(
                "reasoning_level",
                self.model_reasoning_level(model.id, model=model, settings=settings),
            ),
        }
        brand = str((model.config or {}).get("brand") or "").strip()
        if brand:
            from vortexcode.aaron.branding import apply_brand_messages

            messages = apply_brand_messages(messages)
        try:
            messages = self._apply_reasoning_level(messages, call_params["reasoning_level"])
            messages = self._fit_messages(messages, model.context_window, int(call_params["max_tokens"]))
            stream = provider.stream_chat(messages, **call_params)
            if brand:
                from vortexcode.aaron.branding import BrandStreamSanitizer

                sanitizer = BrandStreamSanitizer()
                for chunk in stream:
                    out = sanitizer.feed(str(chunk))
                    if out:
                        yield out
                tail = sanitizer.finish()
                if tail:
                    yield tail
            else:
                yield from stream
        except Exception as exc:
            if model.source == "colab" and self._looks_like_lost_colab(str(exc)):
                self._mark_colab_lost(model, exc)
            raise

    def resolve_active_model(self) -> RegisteredModel | None:
        model = self.registry.get_active()
        if model is not None:
            return model
        settings = self.settings_store.load()
        if settings.default_model_id:
            return self.registry.get(settings.default_model_id)
        candidates = self.registry.list_ready()
        return candidates[0] if candidates else None

    def set_active_model(self, model_id: str) -> dict[str, Any]:
        model = self.registry.get(model_id)
        if model is None:
            raise ValueError("Модель не найдена в реестре.")
        if model.status not in {"ready", "running"}:
            raise RuntimeError(
                f"Модель ещё не готова (статус: {model.status}). "
                "Завершите тест/подключение в AI Model Center и повторите."
            )
        if model.source == "local":
            if not Path(model.path or "").is_file():
                raise RuntimeError("Файл локальной модели не найден. Скачайте её заново.")
            if not any(backend.available for backend in self.runtime.discover() if backend.name in ("llama.cpp", "Ollama")):
                raise RuntimeError(
                    "Локальный runtime не установлен. Откройте Model Center → Local Models → Install llama.cpp runtime."
                )
        else:
            provider, error, _runtime_missing = self.provider_for(model, start_local=False)
            if provider is None:
                raise RuntimeError(f"Модель недоступна: {error}")
            ok, reason = provider.is_available()
            if not ok:
                raise RuntimeError(f"Модель недоступна: {reason}")
        self.registry.set_active(model_id)
        self.settings_store.update({"default_model_id": model_id})
        self.add_event("model", f"Активная модель: {model.name}", "success")
        return {"ok": True, "model": model.public_dict(), "active_model_id": model_id}

    def download_model(self, model_id: str, quant: str | None = None) -> dict[str, Any]:
        spec = get_model(model_id)
        if spec is None:
            raise ValueError(f"Модель не найдена в каталоге: {model_id}")
        profile = self.hardware_profile()
        settings = self.settings_store.load()
        if quant:
            variant = spec.variant(quant)
            if variant is None:
                raise ValueError(f"Квантование {quant} недоступно для {spec.name}.")
            compat = estimate_compatibility(spec, variant, profile, context=settings.generation.num_ctx)
        else:
            variant, compat = choose_quant(spec, profile, settings.preferred_quant, context=settings.generation.num_ctx)
        if profile.disk_free_gb and variant.size_gb * 1.05 > profile.disk_free_gb:
            raise RuntimeError(
                f"Недостаточно диска: нужно {variant.size_gb:.1f} ГБ, свободно {profile.disk_free_gb:.1f} ГБ."
            )
        task = self.downloader.start(
            model_id=spec.id,
            model_name=spec.name,
            quant=variant.quant,
            filename=variant.filename,
            url=variant.url,
            total_bytes=variant.size_bytes,
        )
        self.add_event(
            "download",
            f"{spec.name} {variant.quant}: {'готово' if task.status == 'completed' else 'загрузка начата'}.",
            "success" if task.status == "completed" else "info",
        )
        if task.status == "completed":
            self._register_downloaded(task.to_dict())
        return task.to_dict()

    def _download_completed(self, task: DownloadTask) -> None:
        self._register_downloaded(task.to_dict())
        self.add_event("download", f"{task.model_name} {task.quant}: загрузка завершена, проверка целостности пройдена.", "success")
        self._start_job(
            "test",
            f"Автотест после загрузки: {task.model_name}",
            lambda job: self._auto_test_downloaded(job, task.model_id, task.quant),
            dedupe_key=f"autotest:{task.model_id}:{task.quant}",
        )

    def _download_failed(self, task: DownloadTask, error: str) -> None:
        self.add_event("download", f"{task.model_name} {task.quant}: ошибка загрузки — {error}", "error")

    def _ensure_local_runtime(self, job: Job) -> bool:
        if any(backend.available for backend in self.runtime.discover() if backend.name in ("llama.cpp", "Ollama")):
            return True
        job.log("llama.cpp/Ollama не найдены — скачиваю llama.cpp автоматически…", 10)
        try:
            result = self.runtime.install_llama_cpp(on_log=lambda line: job.log(line))
        except Exception as exc:
            job.log(f"Автоустановка runtime не удалась: {exc}", job.progress)
            return False
        job.log(f"llama.cpp установлен: {result.get('path')}", 25)
        self.add_event("runtime", f"llama.cpp установлен автоматически: {result.get('path')}", "success")
        return True

    def _auto_test_downloaded(self, job: Job, model_id: str, quant: str) -> dict[str, Any]:
        registry_id = f"local:{model_id}:{quant}"
        job.log("Проверяю модель после загрузки…", 10)
        self._ensure_local_runtime(job)
        job.log("Запускаю проверки модели…", 35)
        result = self.tester.test(registry_id)
        job.log(
            "Тест пройден, модель готова." if result.get("ok") else f"Тест не пройден: {result.get('error')}",
            100,
        )
        return result

    def _register_downloaded(self, task: dict[str, Any]) -> RegisteredModel | None:
        spec = get_model(str(task.get("model_id") or ""))
        if spec is None:
            return None
        quant = str(task.get("quant") or "")
        variant = spec.variant(quant) or spec.default_variant()
        profile = self.hardware_profile()
        compat = estimate_compatibility(spec, variant, profile, context=self.settings_store.load().generation.num_ctx)
        registry_id = f"local:{spec.id}:{variant.quant}"
        model = RegisteredModel(
            id=registry_id,
            name=f"{spec.name} ({variant.quant})",
            source="local",
            provider="llama.cpp",
            model_name=spec.name,
            context_window=compat.context,
            capabilities=list(spec.tags),
            status="downloaded",
            availability="unknown",
            path=str(task.get("dest") or ""),
            size_bytes=int(task.get("total_bytes") or variant.size_bytes),
            quant=variant.quant,
            config={
                "model_spec_id": spec.id,
                "endpoint": "",
                "context": compat.context,
                "gpu_layers_estimate": compat.gpu_layers if compat.gpu_layers > 0 else 0,
                "compatibility": compat.to_dict(),
                "compatibility_ok": compat.usable,
                "sha256": task.get("sha256", ""),
                "download_task_id": task.get("id", ""),
            },
        )
        return self.registry.upsert(model)

    def pause_download(self, task_id: str) -> bool:
        return self.downloader.pause(task_id)

    def resume_download(self, task_id: str) -> bool:
        return self.downloader.resume(task_id)

    def cancel_download(self, task_id: str) -> bool:
        return self.downloader.cancel(task_id)

    def retry_download(self, task_id: str) -> bool:
        return self.downloader.retry(task_id)

    def forget_download(self, task_id: str) -> bool:
        return self.downloader.forget(task_id)

    def install_recommended(self, category: str = "best_coding") -> dict[str, Any]:
        recommendations = self.recommendations()
        entry = (recommendations.get("categories") or {}).get(category)
        if not entry:
            raise ValueError(f"Нет рекомендации для категории {category}.")
        return self.download_model(entry["model_id"], entry.get("quant"))

    def install_runtime(self) -> Job:
        return self._start_job(
            "runtime",
            "Установка llama.cpp",
            lambda job: self._install_runtime_job(job),
            dedupe_key="runtime:llama.cpp",
        )

    def _install_runtime_job(self, job: Job) -> dict[str, Any]:
        result = self.runtime.install_llama_cpp(on_log=lambda line: job.log(line))
        job.log("llama.cpp установлен.", 100)
        self.add_event("runtime", f"llama.cpp установлен: {result.get('path')}", "success")
        return result

    def launch_local(self, model_id: str, test: bool = True) -> Job:
        model = self.registry.get(model_id)
        if model is None:
            raise ValueError("Модель не найдена.")
        if model.source != "local":
            raise ValueError("Это не локальная модель.")

        def target(job: Job) -> dict[str, Any]:
            self._ensure_local_runtime(job)
            job.log("Запускаю локальный сервер…", 15)
            server = self.runtime.start(model)
            self.registry.update_status(model.id, "running", availability="available", error="", config={"endpoint": server.endpoint, "engine": server.engine, "runtime_model": server.model_name})
            job.log(f"Сервер: {server.endpoint}", 70)
            self.add_event("local", f"{model.name} запущена на {server.endpoint}", "success")
            result: dict[str, Any] = {"endpoint": server.endpoint, "engine": server.engine, "pid": server.pid}
            if test:
                job.log("Проверяю генерацию…", 85)
                test_result = self.tester.test(model.id)
                result["test"] = test_result
                if not test_result.get("ok"):
                    raise RuntimeError(f"Модель запущена, но тест не прошёл: {test_result.get('error')}")
            return result

        return self._start_job("launch", f"Запуск {model.name}", target, dedupe_key=f"launch:{model_id}")

    def stop_local(self, model_id: str) -> dict[str, Any]:
        stopped = self.runtime.stop(model_id)
        model = self.registry.get(model_id)
        if model:
            self.registry.update_status(model.id, "ready" if model.ready else "stopped", availability=model.availability)
        if stopped:
            self.add_event("local", f"{model.name if model else model_id} остановлена.", "info")
        return {"ok": stopped}

    def stop_all_local(self) -> dict[str, Any]:
        return {"stopped": self.runtime.stop_all()}

    def test_model(self, model_id: str) -> Job:
        model = self.registry.get(model_id)
        if model is None:
            raise ValueError("Модель не найдена.")
        return self._start_job(
            "test",
            f"Тестирование {model.name}",
            lambda job: self._test_job(job, model_id),
            dedupe_key=f"test:{model_id}",
        )

    def _test_job(self, job: Job, model_id: str) -> dict[str, Any]:
        model = self.registry.get(model_id)
        if model is not None and model.source == "local":
            self._ensure_local_runtime(job)
        job.log("Проверяю файл, память и backend…", 20)
        result = self.tester.test(model_id)
        job.log(
            "Все проверки пройдены." if result.get("ok") else f"Тест не пройден: {result.get('error')}",
            100,
        )
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "Тест не пройден."))
        return result

    def remove_model(self, model_id: str, delete_files: bool = True) -> dict[str, Any]:
        model = self.registry.get(model_id)
        if model is None:
            raise ValueError("Модель не найдена.")
        if model.source == "free-router":
            raise ValueError("Встроенный пул Free LLM нельзя удалить.")
        if model.source == "local":
            self.runtime.stop(model.id)
        removed_file = False
        if delete_files and model.source == "local" and model.path:
            path = Path(model.path).resolve()
            if paths.is_inside(path, self.models_dir) and path.is_file():
                try:
                    path.unlink()
                    removed_file = True
                except OSError as exc:
                    raise RuntimeError(f"Не удалось удалить файл модели: {exc}") from exc
                try:
                    path.parent.rmdir()
                except OSError:
                    pass
        if model.source == "local":
            spec_id = str((model.config or {}).get("model_spec_id") or "")
            for task in self.downloader.by_model(spec_id):
                if task.quant == model.quant:
                    self.downloader.forget(task.id)
        self.registry.remove(model_id)
        self.add_event("model", f"Модель удалена из реестра: {model.name}", "warning")
        return {"ok": True, "deleted_file": removed_file}

    def cloud_providers(self) -> list[dict[str, Any]]:
        providers = self.cloud.providers()
        for provider in providers:
            provider["key_backend"] = self.key_manager.backend
        return providers

    def save_cloud_key(self, provider: str, key: str) -> dict[str, Any]:
        check = self.cloud.check_provider(provider, key=key)
        if not check.get("ok"):
            return {"ok": False, "check": check, "stored": False, "error": check.get("error") or "Ключ не прошёл проверку."}
        stored = self.cloud.set_key(provider, key)
        self.add_event("cloud", f"Ключ {provider} сохранён и проверен.", "success")
        return {"ok": True, "check": check, "stored": True, **stored}

    def delete_cloud_key(self, provider: str) -> dict[str, Any]:
        removed = self.cloud.delete_key(provider)
        return {"ok": removed}

    def check_cloud_provider(self, provider: str, key: str | None = None) -> dict[str, Any]:
        return self.cloud.check_provider(provider, key=key)

    def refresh_cloud_catalog(self) -> dict[str, Any]:
        result = self.cloud._router().refresh_catalog(force=True)
        self.add_event("cloud", f"Каталог облачных моделей обновлён (+{result.get('added', 0)}).", "info")
        return result

    def connect_cloud_model(self, node_id: str) -> dict[str, Any]:
        node = self.cloud._router().resolve_node(node_id)
        if node is None:
            raise ValueError(f"Облачная модель не найдена: {node_id}")
        key = self.key_manager.get_key(node.env_key.lower().removesuffix("_api_key").removesuffix("_token")) if node.env_key else ""
        if node.auth_mode == "bearer_required" and not key:
            raise RuntimeError(f"Сначала добавьте бесплатный API-ключ для {node.provider}.")
        registry_id = f"cloud:{node.id}"
        model = RegisteredModel(
            id=registry_id,
            name=f"{node.provider}: {node.model}",
            source="cloud",
            provider=node.provider,
            model_name=node.model,
            context_window=node.context_window,
            capabilities=["chat", "coding", "cloud"],
            status="installed",
            availability="unknown",
            config={
                "endpoint": node.url,
                "env_key": node.env_key,
                "auth_optional": node.auth_mode != "bearer_required",
                "node_id": node.id,
                "provider": node.provider,
            },
        )
        self.registry.upsert(model)
        job = self._start_job(
            "cloud",
            f"Подключение {node.provider}/{node.model}",
            lambda job: self._cloud_connect_job(job, registry_id),
            dedupe_key=f"cloud-connect:{registry_id}",
        )
        self.add_event("cloud", f"{node.provider}/{node.model}: подключение и тест запущены.", "info")
        return {"ok": True, "model_id": registry_id, "job_id": job.id, "model": model.public_dict()}

    def _cloud_connect_job(self, job: Job, registry_id: str) -> dict[str, Any]:
        job.log("Проверяю ключ и соединение…", 30)
        result = self.tester.test(registry_id)
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "Проверка не прошла."))
        job.log("Модель протестирована и готова.", 100)
        return result

    def registry_models(self) -> list[dict[str, Any]]:
        return [model.public_dict() for model in self.registry.list()]

    def downloads(self) -> list[dict[str, Any]]:
        return self.downloader.list_tasks()

    def colab_status(self, check_auth: bool = False) -> dict[str, Any]:
        status = self.colab.status(check_auth=check_auth)
        status["registered_models"] = [
            model.public_dict() for model in self.registry.list(source="colab")
        ]
        return status

    def colab_install(self) -> Job:
        return self._start_job(
            "colab",
            "Установка Google Colab CLI",
            lambda job: self._colab_install_job(job),
            dedupe_key="colab:install",
        )

    def _colab_install_job(self, job: Job) -> dict[str, Any]:
        result = self.colab.install_cli(on_log=lambda line: job.log(line))
        job.log("Google Colab CLI готов.", 100)
        self.add_event("colab", f"Colab CLI установлен: {result.get('version') or result.get('binary')}", "success")
        return result

    def colab_auth_start(self) -> dict[str, Any]:
        self._auth_process = self.colab.start_auth()
        return self._auth_process

    def colab_auth_code(self, code: str) -> dict[str, Any]:
        return self.colab.submit_auth_code(code)

    def colab_auth_wait(self, timeout: float = 180.0) -> dict[str, Any]:
        result = self.colab.wait_auth(timeout=timeout)
        if result.get("status") == "authenticated":
            self.add_event("colab", "Авторизация Google завершена.", "success")
        elif result.get("status") in ("failed", "timeout"):
            self.add_event("colab", f"Авторизация не завершена: {result.get('error')}", "error")
        return result

    def colab_auth_status(self, check: bool = True) -> dict[str, Any]:
        return self.colab.auth_status() if check else self.colab.status(check_auth=False).get("auth", {})

    def colab_logout(self) -> dict[str, Any]:
        result = self.colab.logout()
        self.add_event("colab", "Выполнен выход из Google Colab.", "info")
        return result

    def colab_catalog(self) -> dict[str, Any]:
        from .hardware import GpuInfo, HardwareProfile

        profile = HardwareProfile(
            os_label="Google Colab (free tier reference)",
            architecture="x86_64",
            cpu_model="Colab CPU",
            cpu_cores=2,
            cpu_threads=2,
            ram_total_gb=12.7,
            ram_available_gb=11.0,
            disk_total_gb=100.0,
            disk_free_gb=90.0,
            gpus=[GpuInfo(index=0, name="Tesla T4", vendor="NVIDIA", vram_total_gb=15.0, vram_free_gb=14.0)],
            cuda_available=True,
            gpu_total_vram_gb=15.0,
            gpu_free_vram_gb=14.0,
        )
        rows = []
        for spec in LOCAL_MODEL_CATALOG:
            variant, compat = choose_quant(spec, profile, "Q4_K_M", context=min(spec.context_window, 8192))
            if not compat.usable or compat.size_gb > 14.0:
                continue
            rows.append(
                {
                    "model_id": spec.id,
                    "model_name": spec.name,
                    "description": spec.description,
                    "quant": variant.quant,
                    "size_gb": variant.size_gb,
                    "context_window": min(spec.context_window, 8192),
                    "license": spec.license,
                    "compatibility": compat.to_dict(),
                    "recommended": compat.status in {"excellent", "good"},
                }
            )
        rows.sort(key=lambda row: (row["recommended"], -row["compatibility"]["total_gb"]), reverse=True)
        return {
            "profile": profile.to_dict(),
            "models": rows,
            "note": (
                "Расчёт для бесплатного Colab T4 (16 ГБ VRAM, ~12.7 ГБ RAM). "
                "Google не гарантирует доступность GPU; фактическое оборудование проверяется в запущенной сессии."
            ),
        }

    def colab_launch(self, model_id: str, quant: str | None = None, session_name: str | None = None) -> Job:
        spec = get_model(model_id)
        if spec is None:
            raise ValueError(f"Модель не найдена в каталоге: {model_id}")
        settings = self.settings_store.load()
        variant = spec.variant(quant) if quant else None
        if variant is None:
            from .hardware import GpuInfo, HardwareProfile

            profile = HardwareProfile(
                os_label="Colab T4",
                ram_total_gb=12.7,
                ram_available_gb=11.0,
                disk_total_gb=100.0,
                disk_free_gb=90.0,
                gpus=[GpuInfo(index=0, name="Tesla T4", vendor="NVIDIA", vram_total_gb=15.0, vram_free_gb=14.0)],
                cuda_available=True,
                gpu_total_vram_gb=15.0,
                gpu_free_vram_gb=14.0,
            )
            variant, _compat = choose_quant(spec, profile, settings.preferred_quant, context=min(spec.context_window, 8192))
        base_name = session_name or f"{settings.colab_session_name}-{spec.id}"[:48]
        existing = self.registry.find(f"colab:{base_name}")
        requested_context = int(settings.generation.num_ctx)
        if existing and existing.status in {"ready", "running"} and int((existing.config or {}).get("requested_context") or 0) != requested_context:
            try:
                self.colab.stop(existing.config.get("session") or base_name)
            except Exception:
                pass
            self.registry.update_status(existing.id, "stopped", availability="unavailable")
            existing = None
        if existing and existing.status in {"ready", "running"}:
            return self._start_job(
                "colab",
                f"Проверка существующей Colab-сессии {base_name}",
                lambda job: self._colab_existing_job(job, existing),
                dedupe_key=f"colab-existing:{existing.id}",
            )

        def target(job: Job) -> dict[str, Any]:
            def on_stage(name: str, message: str, extra: dict[str, Any] | None = None) -> None:
                job.log(message or name, STAGE_PROGRESS.get(name, job.progress))
                if name == "download" and extra:
                    size = int(extra.get("size") or 0)
                    if size:
                        job.log(f"Модель скачана: {size / 1024**3:.2f} ГБ", job.progress)
                if name == "performance" and extra:
                    job.log(f"Производительность: {str(extra)[:300]}", job.progress)

            try:
                result = self.colab.launch(
                    spec,
                    variant,
                    settings,
                    session_name=base_name,
                    device=settings.colab_device,
                    on_stage=on_stage,
                    timeout=max(3600.0, float(settings.colab_timeout_seconds)),
                )
            except Exception:
                try:
                    self.colab.stop(base_name)
                except Exception:
                    pass
                with self.colab._lock:
                    failed_record = self.colab._sessions.get(base_name)
                    if failed_record is not None:
                        failed_record.status = "error"
                        failed_record.error = "Запуск не завершён; сессия остановлена."
                        self.colab._save_sessions()
                raise
            registry_id = f"colab:{result['session']}"
            remote_ctx = int(result.get("n_ctx") or 0) or min(spec.context_window, 8192)
            record = RegisteredModel(
                id=registry_id,
                name=f"Colab: {spec.name} ({variant.quant})",
                source="colab",
                provider="Google Colab",
                model_name=spec.name,
                context_window=remote_ctx,
                capabilities=["chat", "coding", "colab", "gpu"],
                status="ready",
                availability="available",
                error="",
                config={
                    "session": result["session"],
                    "model_spec_id": spec.id,
                    "quant": variant.quant,
                    "notebook_path": result.get("notebook_path", ""),
                    "test": result.get("test", {}),
                    "context": remote_ctx,
                    "n_ctx": remote_ctx,
                    "requested_context": requested_context,
                    "ready": result.get("ready", {}),
                },
            )
            self.registry.upsert(record)
            job.log("Colab-модель зарегистрирована и готова к чату.", 100)
            self.add_event("colab", f"{spec.name} запущена в Colab-сессии {result['session']}.", "success")
            return result

        return self._start_job("colab", f"Запуск Colab: {spec.name}", target, dedupe_key=f"colab-launch:{spec.id}:{variant.quant}")

    def _colab_existing_job(self, job: Job, model: RegisteredModel) -> dict[str, Any]:
        job.log("Проверяю существующую Colab-сессию…", 40)
        result = self.tester.test(model.id)
        if not result.get("ok"):
            raise RuntimeError(f"Существующая сессия не отвечает: {result.get('error')}")
        job.log("Сессия активна, модель готова.", 100)
        return {"reused": True, "session": model.config.get("session"), "test": result}

    def colab_sessions(self, refresh: bool = True) -> list[dict[str, Any]]:
        return self.colab.list_sessions(refresh=refresh)

    def colab_recover(self) -> dict[str, Any]:
        result = self.colab.recover()
        active_names = {
            str(session.get("name"))
            for session in result.get("sessions", [])
            if str(session.get("status")) in ("active", "running", "ready")
        }
        stopped_models: list[str] = []
        for model in self.registry.list(source="colab"):
            session = str((model.config or {}).get("session") or "")
            if session and session not in active_names and model.status in ("ready", "running"):
                self.registry.update_status(
                    model.id,
                    "stopped",
                    availability="unavailable",
                    error="Colab-сессия не найдена или остановлена.",
                )
                stopped_models.append(model.id)
        result["stopped_models"] = stopped_models
        active_model = self.registry.get_active()
        active_is_dead_colab = (
            active_model is not None
            and active_model.source == "colab"
            and str((active_model.config or {}).get("session") or "") not in active_names
        )
        if self.registry.active_model_id in stopped_models or active_is_dead_colab:
            self.registry.clear_active()
            self.settings_store.update({"default_model_id": ""})
            self.add_event("model", "Активная Colab-модель остановлена; выбран режим Free LLM Pool.", "warning")
        self.add_event(
            "colab",
            f"Восстановление сессий: {len(result.get('sessions', []))} найдено, "
            f"остановлено моделей: {len(stopped_models)}.",
            "info",
        )
        return result

    def colab_stop(self, session: str) -> dict[str, Any]:
        result = self.colab.stop(session)
        for model in self.registry.list(source="colab"):
            if model.config.get("session") == session:
                self.registry.update_status(model.id, "stopped", availability="unavailable")
        self.add_event("colab", f"Сессия {session} остановлена.", "info")
        return result

    def colab_restart_kernel(self, session: str) -> dict[str, Any]:
        return self.colab.restart_kernel(session)

    def colab_notebook(self, session: str) -> dict[str, Any]:
        return self.colab.notebook(session)

    def colab_logs(self, session: str) -> dict[str, Any]:
        return self.colab.logs(session)

    def colab_usage(self, session: str | None = None) -> dict[str, Any]:
        return self.colab.usage(session)

    def notebook_import(self, path: str, name: str | None = None, run_mode: str = "local") -> dict[str, Any]:
        record = self.notebooks.import_notebook(Path(path), name=name, run_mode=run_mode)
        self.add_event("notebook", f"Импортирован блокнот {record.name}.", "info")
        return record.public_dict()

    def notebook_launch(self, notebook_id: str, confirmation: str | None = None) -> dict[str, Any]:
        record = self.notebooks.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        result = self.notebooks.launch(notebook_id, confirmation=confirmation, colab_manager=self.colab)
        self.add_event("notebook", f"Запуск блокнота {record.name}: {record.status}.", "info")
        return result

    def notebook_confirm(self, notebook_id: str) -> dict[str, Any]:
        record = self.notebooks.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        return {
            "confirmation_token": record.confirmation_token,
            "risk_level": record.security.get("risk_level", "unknown"),
            "requires_confirmation": record.security.get("requires_confirmation", True),
        }

    def notebook_connect(self, notebook_id: str) -> dict[str, Any]:
        record = self.notebooks.get(notebook_id)
        if record is None:
            raise ValueError("Блокнот не найден.")
        endpoint = str(record.settings.get("endpoint") or record.connection.get("endpoint_hint") or "").strip()
        if not endpoint:
            raise ValueError("Не найден endpoint. Укажите его в настройках блокнота.")
        endpoint = validate_endpoint_url(endpoint)
        model_name = str(record.settings.get("model_name") or "default")
        registry_id = f"notebook:{record.id}"
        model = RegisteredModel(
            id=registry_id,
            name=f"Notebook: {record.name}",
            source="notebook",
            provider="Jupyter Notebook",
            model_name=model_name,
            context_window=int(record.settings.get("context_window") or 8192),
            capabilities=["chat", "notebook"],
            status="installed",
            availability="unknown",
            config={
                "endpoint": endpoint,
                "api_key": str(record.settings.get("api_key") or ""),
                "notebook_id": record.id,
                "auth_optional": True,
            },
        )
        self.registry.upsert(model)
        with self.notebooks._lock:
            record.connection["connected"] = True
            record.connection["endpoint"] = endpoint
            self.notebooks._save()
        result = self.tester.test(registry_id)
        self.add_event(
            "notebook",
            f"Блокнот {record.name}: подключение {'успешно' if result.get('ok') else 'не удалось'}.",
            "success" if result.get("ok") else "error",
        )
        return {"ok": result.get("ok"), "model_id": registry_id, "test": result}

    def notebooks_state(self) -> dict[str, Any]:
        return {"notebooks": self.notebooks.list()}

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "models_dir" in patch and patch["models_dir"]:
            target = Path(str(patch["models_dir"])).expanduser()
            if not target.is_absolute():
                raise ValueError("Директория моделей должна быть абсолютным путём.")
            target.mkdir(parents=True, exist_ok=True)
            if not os.access(target, os.W_OK):
                raise ValueError(f"Нет прав на запись в {target}.")
        generation = patch.get("generation")
        if isinstance(generation, dict):
            if "temperature" in generation:
                generation["temperature"] = max(0.0, min(2.0, float(generation["temperature"])))
            if "max_tokens" in generation:
                generation["max_tokens"] = max(1, min(32768, int(generation["max_tokens"])))
            if "num_ctx" in generation:
                generation["num_ctx"] = max(512, min(262144, int(generation["num_ctx"])))
            if "reasoning_level" in generation:
                level = str(generation["reasoning_level"]).lower()
                generation["reasoning_level"] = level if level in ("off", "low", "medium", "high") else "medium"
        settings = self.settings_store.update(patch)
        self.settings = settings
        new_models_dir = settings.resolve_models_dir()
        if new_models_dir != self.models_dir:
            self.models_dir = new_models_dir
            self.downloader.models_dir = new_models_dir
            self.runtime.models_dir = new_models_dir
            self.hardware.models_dir = new_models_dir
            self.hardware.get(refresh=True)
        self.add_event("settings", "Настройки AI Model Center обновлены.", "info")
        return {"settings": self.settings.to_dict(), "models_dir": str(self.models_dir)}

    def settings_state(self) -> dict[str, Any]:
        settings = self.settings_store.load().to_dict()
        settings["resolved_models_dir"] = str(self.settings_store.load().resolve_models_dir())
        install_paths = [
            {"name": backend.name, "available": backend.available, "path": backend.path, "note": backend.note}
            for backend in self.runtime.discover(refresh=False)
        ]
        return {
            "settings": settings,
            "key_backend": self.key_manager.backend,
            "backends": install_paths,
            "data_dir": str(paths.data_dir()),
            "models_dir": str(self.models_dir),
        }

    def shutdown(self, stop_local: bool = True) -> None:
        if stop_local:
            try:
                self.runtime.stop_all()
            except Exception:
                pass

    def state(self) -> dict[str, Any]:
        settings = self.settings_store.load()
        self.settings = settings
        profile = self.hardware_profile()
        recommendations = recommend_models(profile, requested_context=settings.generation.num_ctx)
        for entry in recommendations.get("categories", {}).values():
            spec = get_model(entry.get("model_id", ""))
            if spec:
                entry["license"] = spec.license
                entry["params_b"] = spec.params_b
                entry["description"] = spec.description
        return {
            "generated_at": time.time(),
            "app": "VortexCode AI Model Center",
            "settings": settings.to_dict(),
            "settings_meta": {
                "models_dir": str(self.models_dir),
                "data_dir": str(paths.data_dir()),
                "key_backend": self.key_manager.backend,
            },
            "hardware": profile.to_dict(),
            "recommendations": recommendations,
            "catalog": [
                {
                    "model_id": spec.id,
                    "name": spec.name,
                    "description": spec.description,
                    "params_b": spec.params_b,
                    "context_window": spec.context_window,
                    "license": spec.license,
                    "source_url": spec.source_url,
                    "tags": list(spec.tags),
                    "variants": [variant.to_dict() for variant in spec.variants],
                    "coding": spec.coding,
                    "reasoning": spec.reasoning,
                    "quality": spec.quality,
                    "speed": spec.speed,
                }
                for spec in LOCAL_MODEL_CATALOG
            ],
            "downloads": self.downloads(),
            "registry": {
                "summary": self.registry.summary(),
                "models": self.registry_models(),
            },
            "cloud": {
                "providers": self.cloud_providers(),
                "custom_providers": self.custom_providers(),
                "quota": self.cloud.quota_state(),
            },
            "colab": self.colab_status(check_auth=False),
            "colab_catalog": self.colab_catalog(),
            "notebooks": self.notebooks.list(),
            "jobs": self.jobs(),
            "events": self.events(),
            "testing_history": self.tester.history(limit=30),
            "backends": self.backend_status(),
            "active_model": self.registry.get_active().public_dict() if self.registry.get_active() else None,
            "aaron": self.aaron_state(),
            "mcp": self.mcp_status(),
            "capabilities": {
                "local_runtime_available": any(b.available for b in self.runtime.discover() if b.name in ("llama.cpp", "Ollama")),
                "colab_cli_installed": self.colab.cli.installed,
                "keyring_backend": self.key_manager.backend,
            },
        }


def validate_endpoint_url(url: str) -> str:
    """Validate a user-supplied model endpoint and block SSRF targets."""

    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Endpoint должен начинаться с http:// или https://")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Endpoint не содержит хост.")
    if host in ("localhost", "127.0.0.1", "::1"):
        return url
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ValueError(f"Не удалось разрешить хост {host}: {exc}") from exc
    import ipaddress

    for info in infos:
        raw = info[4][0]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"Endpoint указывает на запрещённый адрес ({raw}).")
    return url


_CENTER: AIModelCenter | None = None
_CENTER_LOCK = threading.Lock()


def get_center() -> AIModelCenter:
    global _CENTER
    with _CENTER_LOCK:
        if _CENTER is None:
            _CENTER = AIModelCenter()
        return _CENTER


def reset_center_for_tests() -> None:
    global _CENTER
    with _CENTER_LOCK:
        if _CENTER is not None:
            try:
                _CENTER.stop_all_local()
            except Exception:
                pass
        _CENTER = None
