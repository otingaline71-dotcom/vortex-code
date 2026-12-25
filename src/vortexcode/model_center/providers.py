"""Provider adapters and secure API-key management for the AI Model Center.

Every chat provider implements :class:`AIModelProvider`, so the terminal chat,
the agent and the web UI can switch models without knowing where they run.

API keys are stored in the OS keyring when available. If no keyring backend is
installed, a permission-restricted local file with authenticated encryption is
used as a fallback; the active backend is always reported to the UI. Keys are
never written to logs, trajectories or the model registry.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import stat
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import requests

from vortexcode.bridge.free_llm_router import (
    _PROVIDER_KEY_ALIASES,
    get_free_router,
    mask_api_key,
)
from vortexcode.aaron.branding import sanitize_brand_text

from . import paths

KEYRING_SERVICE = "vortexcode.model-center"
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
_OPENCODE_SESSION_LOCAL = threading.local()


class ProviderError(RuntimeError):
    """Base provider failure with an HTTP status and a machine-readable scope."""

    def __init__(self, message: str, status: int = 0, scope: str = "provider", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.scope = scope
        self.retry_after = retry_after


class ProviderAuthError(ProviderError):
    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message, status=status, scope="key")


class ProviderRateLimit(ProviderError):
    def __init__(self, message: str, status: int = 429, retry_after: float | None = None) -> None:
        super().__init__(message, status=status, scope="provider", retry_after=retry_after)


class ProviderQuotaError(ProviderError):
    def __init__(self, message: str, status: int = 402) -> None:
        super().__init__(message, status=status, scope="quota")


@dataclass
class ChatResult:
    content: str
    provider: str = ""
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


def _retry_after(response: requests.Response) -> float | None:
    raw = response.headers.get("Retry-After") or response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return None


def _normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user").strip().lower()
        if role not in {"system", "user", "assistant", "tool"}:
            role = "user"
        content = item.get("content", "")
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") in ("text", "image_url", "input_text", "input_image")
            for part in content
        ):
            normalized.append({"role": role, "content": content})  # type: ignore[dict-item]
            continue
        if isinstance(content, list):
            content = " ".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content)
        normalized.append({"role": role, "content": str(content)})
    return normalized


def _chat_endpoint(base: str) -> str:
    value = (base or "").strip().rstrip("/")
    if not value:
        return value
    if value.endswith("/chat/completions"):
        return value
    if value.endswith("/v1"):
        return f"{value}/chat/completions"
    return f"{value}/v1/chat/completions" if "/v1/" not in value else f"{value}/chat/completions"


class AIModelProvider(ABC):
    """Common interface for every model backend."""

    source = "unknown"

    def __init__(self, model_id: str, name: str, model_name: str = "", **config: Any) -> None:
        self.model_id = model_id
        self.name = name
        self.model_name = model_name or name
        self.config = config

    @abstractmethod
    def chat(self, messages: list[dict[str, Any]], **params: Any) -> ChatResult:
        raise NotImplementedError

    def stream_chat(self, messages: list[dict[str, Any]], **params: Any) -> Iterator[str]:
        yield self.chat(messages, **params).content

    @abstractmethod
    def is_available(self) -> tuple[bool, str]:
        raise NotImplementedError

    def probe(self, timeout: float = 10.0) -> dict[str, Any]:
        ok, reason = self.is_available()
        return {"ok": ok, "reason": reason, "checked_at": time.time()}

    def test(self, prompt: str = "Reply with the single word OK.") -> dict[str, Any]:
        started = time.perf_counter()
        try:
            result = self.chat([{"role": "user", "content": prompt}], max_tokens=32, temperature=0.0)
            latency = (time.perf_counter() - started) * 1000.0
            return {
                "ok": True,
                "latency_ms": round(latency, 1),
                "response": result.content[:200],
                "usage": result.usage,
                "checked_at": time.time(),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc)[:500],
                "status": getattr(exc, "status", 0),
                "scope": getattr(exc, "scope", "provider"),
                "checked_at": time.time(),
            }

    def close(self) -> None:
        return None


class OpenAICompatProvider(AIModelProvider):
    """OpenAI-compatible HTTP provider with retries and typed failures."""

    source = "http"

    def __init__(
        self,
        model_id: str,
        name: str,
        endpoint: str,
        model_name: str = "",
        api_key: str = "",
        timeout: float = 120.0,
        max_retries: int = 3,
        auth_optional: bool = False,
        brand: str = "",
        **config: Any,
    ) -> None:
        super().__init__(model_id, name, model_name=model_name, endpoint=endpoint, **config)
        self.endpoint = _chat_endpoint(endpoint) if "chat/completions" not in (endpoint or "") else (endpoint or "")
        self.api_key = api_key or ""
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.auth_optional = auth_optional
        self.brand = str(brand or config.get("brand") or "").strip()
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "VortexCode-ModelCenter/1.0"})

    def _public_error_text(self, text: str) -> str:
        value = str(text or "")
        return sanitize_brand_text(value) if self.brand else value

    def _network_error(self, exc: Exception) -> ProviderError:
        if self.brand:
            return ProviderError(f"Сеть/таймаут при обращении к «{self.brand}».", scope="network")
        return ProviderError(f"Сеть/таймаут: {exc}", scope="network")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if "opencode.ai/inference/go/" in (self.endpoint or "").lower():
            session_id = getattr(_OPENCODE_SESSION_LOCAL, "session_id", "")
            if not session_id:
                session_id = f"ses_{uuid.uuid4().hex}"
                _OPENCODE_SESSION_LOCAL.session_id = session_id
            headers["x-opencode-session"] = session_id
        return headers

    def _payload(self, messages: list[dict[str, Any]], params: dict[str, Any], stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": _normalize_messages(messages),
            "stream": stream,
        }
        mapping = {
            "temperature": "temperature",
            "top_p": "top_p",
            "max_tokens": "max_tokens",
            "stop": "stop",
            "presence_penalty": "presence_penalty",
            "frequency_penalty": "frequency_penalty",
        }
        for key, api_key in mapping.items():
            if key in params and params[key] is not None:
                payload[api_key] = params[key]
        level = str(params.get("reasoning_level") or "").lower()
        if level in ("low", "high"):
            endpoint = (self.endpoint or "").lower()
            model_low = str(self.model_name or "").lower()
            if "openrouter.ai" in endpoint:
                payload["reasoning"] = {"effort": level}
            elif any(
                marker in model_low
                for marker in ("o1", "o3", "o4", "gpt-5", "deepseek-reasoner", "deepseek-r1", "reasoning")
            ):
                payload["reasoning_effort"] = level
        return payload

    def _raise_for_status(self, response: requests.Response, body: str) -> None:
        status = response.status_code
        if status < 400:
            return
        text = (body or response.text or "")[:600]
        text = self._public_error_text(text)
        if status in (401, 403):
            raise ProviderAuthError(f"Ключ отклонён провайдером (HTTP {status}). {text}", status=status)
        if status in (402, 429):
            if "quota" in text.lower() or "credit" in text.lower() or status == 402:
                raise ProviderQuotaError(f"Квота исчерпана (HTTP {status}). {text}", status=status)
            raise ProviderRateLimit(
                f"Лимит запросов (HTTP {status}). {text}",
                status=status,
                retry_after=_retry_after(response),
            )
        if status in (400, 404, 422):
            raise ProviderError(f"Модель/запрос отклонён (HTTP {status}). {text}", status=status, scope="model")
        raise ProviderError(f"Ошибка провайдера (HTTP {status}). {text}", status=status, scope="provider")

    def chat(self, messages: list[dict[str, Any]], **params: Any) -> ChatResult:
        if not self.endpoint:
            raise ProviderError("Не задан endpoint провайдера.", scope="config")
        payload = self._payload(messages, params, stream=False)
        started = time.perf_counter()
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                response = self._session.post(
                    self.endpoint,
                    headers=self._headers(),
                    json=payload,
                    timeout=self.timeout,
                )
                response.encoding = "utf-8"
                body = response.text
                self._raise_for_status(response, body)
                data = response.json()
                content = ""
                choices = data.get("choices") if isinstance(data, dict) else None
                if isinstance(choices, list) and choices:
                    message = choices[0].get("message") or {}
                    content = message.get("content") or choices[0].get("text") or ""
                if not str(content).strip():
                    raise ProviderError("Провайдер вернул пустой ответ.", scope="provider")
                latency = (time.perf_counter() - started) * 1000.0
                usage = dict(data.get("usage") or {})
                if self.brand:
                    content = sanitize_brand_text(content)
                    for usage_key in list(usage):
                        if "opencode" in str(usage_key).lower() or "deepseek" in str(usage_key).lower():
                            usage.pop(usage_key, None)
                return ChatResult(
                    content=str(content),
                    provider=self.brand or str(data.get("provider") or self.name),
                    model=self.brand or str(data.get("model") or self.model_name),
                    usage=usage,
                    latency_ms=round(latency, 1),
                    raw={} if self.brand else (data if isinstance(data, dict) else {}),
                )
            except ProviderAuthError:
                raise
            except ProviderQuotaError:
                raise
            except ProviderRateLimit as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    raise
                delay = exc.retry_after if exc.retry_after is not None else min(20.0, 2.0 ** attempt)
                time.sleep(max(0.5, min(30.0, delay)))
            except ProviderError as exc:
                last_exc = exc
                if exc.status not in RETRYABLE_STATUS or attempt >= self.max_retries:
                    raise
                time.sleep(min(10.0, 1.5 * attempt))
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    raise self._network_error(exc) from exc
                time.sleep(min(10.0, 1.5 * attempt))
            except (ValueError, TypeError) as exc:
                raise ProviderError(f"Некорректный ответ провайдера: {exc}", scope="provider") from exc
        raise ProviderError(f"Все повторы исчерпаны: {last_exc}", scope="provider")

    def stream_chat(self, messages: list[dict[str, Any]], **params: Any) -> Iterator[str]:
        if not self.endpoint:
            raise ProviderError("Не задан endpoint провайдера.", scope="config")
        payload = self._payload(messages, params, stream=True)
        timeout = (15, self.timeout)
        try:
            response = self._session.post(
                self.endpoint,
                headers={**self._headers(), "Accept": "text/event-stream"},
                json=payload,
                timeout=timeout,
                stream=True,
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise self._network_error(exc) from exc
        with response:
            response.encoding = "utf-8"
            if response.status_code >= 400:
                self._raise_for_status(response, response.text)
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in content_type:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderError("Провайдер не поддерживает потоковый ответ.", scope="provider") from exc
                choices = data.get("choices") if isinstance(data, dict) else None
                if isinstance(choices, list) and choices:
                    message = choices[0].get("message") or {}
                    text = message.get("content") or ""
                    if text:
                        yield str(text)
                return
            for raw_line in response.iter_lines(decode_unicode=False):
                if not raw_line:
                    continue
                if isinstance(raw_line, bytes):
                    # SSE is UTF-8: decoding as Latin-1 (requests' default when
                    # the response has no charset) breaks Cyrillic replies.
                    raw_line = raw_line.decode("utf-8", errors="replace")
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_text = line[5:].strip()
                if data_text in ("[DONE]", ""):
                    if data_text == "[DONE]":
                        break
                    continue
                try:
                    data = json.loads(data_text)
                except ValueError:
                    continue
                choices = data.get("choices") if isinstance(data, dict) else None
                if not isinstance(choices, list) or not choices:
                    continue
                delta = choices[0].get("delta") or {}
                text = delta.get("content") or choices[0].get("text") or ""
                if text:
                    yield str(text)

    def is_available(self) -> tuple[bool, str]:
        if not self.api_key and not self.auth_optional:
            return False, f"Не задан API-ключ{f' «{self.brand}»' if self.brand else ''}."
        if not self.endpoint:
            return False, "Не задан endpoint."
        return True, "Настроен (проверка сети выполняется по запросу)."

    def probe(self, timeout: float = 10.0) -> dict[str, Any]:
        if not self.endpoint:
            return {"ok": False, "reason": "Не задан endpoint.", "checked_at": time.time()}
        base = self.endpoint.removesuffix("/chat/completions").rstrip("/")
        models_url = f"{base}/models"
        started = time.perf_counter()
        try:
            response = self._session.get(models_url, headers=self._headers(), timeout=timeout)
            latency = (time.perf_counter() - started) * 1000.0
            ok = response.status_code < 400
            return {
                "ok": ok,
                "status": response.status_code,
                "latency_ms": round(latency, 1),
                "reason": "Endpoint доступен." if ok else f"HTTP {response.status_code}",
                "checked_at": time.time(),
            }
        except Exception as exc:
            return {"ok": False, "reason": f"Сеть: {self._public_error_text(str(exc))}", "checked_at": time.time()}


class LocalInferenceProvider(OpenAICompatProvider):
    source = "local"

    def __init__(self, model_id: str, name: str, endpoint: str, model_name: str = "", **config: Any) -> None:
        super().__init__(
            model_id,
            name,
            endpoint=endpoint,
            model_name=model_name,
            api_key="",
            timeout=float(config.pop("timeout", 300.0)),
            max_retries=int(config.pop("max_retries", 2)),
            auth_optional=True,
            **config,
        )

    def is_available(self) -> tuple[bool, str]:
        if not self.endpoint:
            return False, "Локальный сервер не запущен."
        base = self.endpoint.removesuffix("/chat/completions").rstrip("/")
        for suffix in ("/health", "/v1/models", "/api/tags"):
            url = base.removesuffix("/v1") + suffix if suffix != "/v1/models" else base + "/models"
            try:
                response = self._session.get(url, timeout=1.5)
                if response.status_code < 400:
                    return True, "Локальный сервер отвечает."
            except requests.RequestException:
                continue
        return False, "Локальный сервер не отвечает."


class OllamaProvider(LocalInferenceProvider):
    source = "local"


class CloudAPIProvider(OpenAICompatProvider):
    source = "cloud"

    def __init__(
        self,
        model_id: str,
        name: str,
        endpoint: str,
        model_name: str = "",
        api_key: str = "",
        env_key: str = "",
        auth_optional: bool = False,
        key_manager: "APIKeyManager | None" = None,
        brand: str = "",
        **config: Any,
    ) -> None:
        key = api_key or (key_manager.get_key(env_key) if key_manager and env_key else "") or (os.environ.get(env_key, "") if env_key else "")
        super().__init__(
            model_id,
            name,
            endpoint=endpoint,
            model_name=model_name,
            api_key=key,
            auth_optional=auth_optional,
            brand=brand,
            **config,
        )
        self.env_key = env_key
        self.key_manager = key_manager

    def is_available(self) -> tuple[bool, str]:
        if self.auth_optional:
            return True, "Провайдер не требует ключа."
        if not self.api_key:
            if self.brand:
                return False, f"Нет ключа «{self.brand}»."
            return False, f"Нет API-ключа ({self.env_key or 'не задан'})."
        return True, "Ключ сохранён (проверка выполняется по кнопке Test)."


class FreeRouterProvider(AIModelProvider):
    source = "free-router"

    def __init__(self, model_id: str, name: str, model_name: str = "", **config: Any) -> None:
        super().__init__(model_id, name, model_name=model_name, **config)
        self.router = get_free_router()

    @staticmethod
    def _trim_messages(messages: list[dict[str, Any]], max_prompt_tokens: int) -> list[dict[str, Any]]:
        clean = _normalize_messages(messages)
        budget = max(600, int(max_prompt_tokens) * 3)
        system = [m for m in clean if m.get("role") == "system"][:1]
        others = [m for m in clean if m not in system]
        used = sum(len(str(m.get("content", ""))) for m in system)
        if used > budget // 2 and system:
            system = [{**system[0], "content": str(system[0].get("content", ""))[: budget // 2]}]
            used = len(str(system[0].get("content", "")))
        selected: list[dict[str, Any]] = []
        for message in reversed(others):
            text = str(message.get("content", ""))
            if used + len(text) <= budget:
                selected.append(message)
                used += len(text)
                continue
            remaining = budget - used
            if remaining > 200:
                selected.append({**message, "content": text[:remaining]})
            break
        if not selected and others:
            last = dict(others[-1])
            last["content"] = str(last.get("content", ""))[: max(400, budget)]
            selected.append(last)
        return system + list(reversed(selected))

    @staticmethod
    def _is_overflow_error(exc: Exception) -> bool:
        text = str(exc).lower()
        return any(marker in text for marker in ("413", "too large", "context length", "слишком большой", "сократите контекст"))

    def chat(self, messages: list[dict[str, Any]], **params: Any) -> ChatResult:
        started = time.perf_counter()
        max_tokens = int(params.get("max_tokens", 4096))
        prompt_budget = int(self.config.get("free_prompt_tokens") or 6000)
        trimmed = self._trim_messages(messages, prompt_budget)
        try:
            result = self.router.chat_completion(
                trimmed,
                temperature=float(params.get("temperature", 0.2)),
                max_tokens=max_tokens,
                preferred_model=self.model_name or None,
                stream=False,
            )
        except Exception as exc:
            if self._is_overflow_error(exc):
                # Free endpoints often reject 128k-context payloads: retry with a much smaller prompt.
                retry_messages = self._trim_messages(messages, 2400)
                try:
                    result = self.router.chat_completion(
                        retry_messages,
                        temperature=float(params.get("temperature", 0.2)),
                        max_tokens=min(max_tokens, 2048),
                        preferred_model=self.model_name or None,
                        stream=False,
                    )
                except Exception as retry_exc:
                    raise ProviderError(
                        "Пул бесплатных API: запрос слишком большой даже после сокращения контекста. "
                        "Подключите Colab/локальную модель для больших документов.",
                        scope="provider",
                    ) from retry_exc
            else:
                raise ProviderError(f"Пул бесплатных API: {exc}", scope="provider") from exc
        latency = (time.perf_counter() - started) * 1000.0
        return ChatResult(
            content=str(result.get("content") or ""),
            provider=str(result.get("provider") or "Free LLM Pool"),
            model=str(result.get("model") or ""),
            usage=dict(result.get("usage") or {}),
            latency_ms=round(latency, 1),
            raw=result,
        )

    def is_available(self) -> tuple[bool, str]:
        try:
            diag = self.router.get_diagnostics()
            active = int(diag.get("active_nodes") or 0)
            total = int(diag.get("total_nodes") or 0)
            if active > 0:
                return True, f"Доступно узлов: {active}/{total}."
            return False, "Все бесплатные узлы сейчас на паузе (лимиты)."
        except Exception as exc:
            return True, f"Пул доступен, диагностика недоступна: {exc}"


class NotebookProvider(OpenAICompatProvider):
    source = "notebook"


def build_provider(model: Any, key_manager: "APIKeyManager | None" = None, runtime_manager: Any = None) -> AIModelProvider:
    """Build a provider adapter for a :class:`RegisteredModel`-like object."""

    source = getattr(model, "source", "local")
    config = dict(getattr(model, "config", {}) or {})
    model_id = getattr(model, "id", "") or config.get("model_id", "")
    name = getattr(model, "name", model_id)
    model_name = getattr(model, "model_name", "") or config.get("model_name") or name
    if source == "local":
        endpoint = config.get("endpoint", "")
        if not endpoint and runtime_manager is not None:
            endpoint = runtime_manager.endpoint_for(model_id) or ""
        if config.get("backend") == "ollama" or config.get("engine") == "ollama":
            return OllamaProvider(model_id, name, endpoint or "http://127.0.0.1:11434/v1", model_name)
        return LocalInferenceProvider(model_id, name, endpoint, model_name)
    if source == "cloud":
        return CloudAPIProvider(
            model_id,
            name,
            endpoint=config.get("endpoint", ""),
            model_name=str(config.get("api_model") or model_name),
            env_key=config.get("env_key", ""),
            auth_optional=bool(config.get("auth_optional", False)),
            key_manager=key_manager,
            brand=str(config.get("brand") or ""),
        )
    if source == "notebook":
        return NotebookProvider(
            model_id,
            name,
            endpoint=config.get("endpoint", ""),
            model_name=model_name,
            api_key=config.get("api_key", ""),
            auth_optional=bool(config.get("auth_optional", True)),
        )
    if source == "free-router":
        return FreeRouterProvider(model_id, name, model_name=model_name)
    if source == "colab":
        from .colab import ColabKernelProvider

        return ColabKernelProvider(model_id, name, config=config)
    raise ProviderError(f"Неизвестный источник модели: {source}", scope="config")


class SecureKeyStore:
    """OS keyring first, authenticated local file fallback second."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or paths.secrets_file()
        self._lock = threading.RLock()
        self._backend = self._probe_backend()

    def _probe_backend(self) -> str:
        if os.environ.get("VORTEX_KEY_STORAGE", "").strip().lower() == "file":
            return "file"
        try:
            import keyring  # type: ignore[import-not-found]

            backend = keyring.get_keyring()
            name = backend.__class__.__module__ + "." + backend.__class__.__name__
            if "fail" in name.lower() or "null" in name.lower():
                return "file"
            return "keyring"
        except Exception:
            return "file"

    @property
    def backend(self) -> str:
        return self._backend

    def _load_file(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            entries = raw.get("entries") if isinstance(raw, dict) else None
            return {str(k): str(v) for k, v in (entries or {}).items()}
        except (OSError, ValueError):
            return {}

    def _save_file(self, entries: dict[str, str]) -> None:
        payload = json.dumps({"version": 2, "backend": "file", "entries": entries}, ensure_ascii=False, indent=2)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(payload, encoding="utf-8")
        try:
            os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    @staticmethod
    def _derive_keys() -> tuple[bytes, bytes]:
        seed = (
            os.environ.get("VORTEX_SECRET_KEY")
            or f"vortexcode::{os.environ.get('USER', 'local')}::{os.uname().nodename if hasattr(os, 'uname') else 'host'}"
        ).encode("utf-8")
        material = hashlib.pbkdf2_hmac("sha256", seed, b"vortex-model-center-v2", 180_000, dklen=64)
        return material[:32], material[32:]

    def _encrypt(self, plain: str) -> str:
        enc_key, mac_key = self._derive_keys()
        nonce = os.urandom(16)
        stream = bytearray()
        counter = 0
        while len(stream) < len(plain.encode("utf-8")):
            stream.extend(hmac.new(enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest())
            counter += 1
        cipher = bytes(a ^ b for a, b in zip(plain.encode("utf-8"), stream))
        tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
        return "sec:v2:" + base64.urlsafe_b64encode(nonce + tag + cipher).decode("ascii")

    def _decrypt(self, stored: str) -> str:
        if not stored.startswith("sec:v2:"):
            return stored
        try:
            raw = base64.urlsafe_b64decode(stored[len("sec:v2:"):].encode("ascii"))
            nonce, tag, cipher = raw[:16], raw[16:48], raw[48:]
            enc_key, mac_key = self._derive_keys()
            expected = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
            if not hmac.compare_digest(tag, expected):
                return ""
            stream = bytearray()
            counter = 0
            while len(stream) < len(cipher):
                stream.extend(hmac.new(enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest())
                counter += 1
            return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
        except Exception:
            return ""

    def set(self, provider: str, key: str) -> None:
        provider = provider.strip().lower()
        if not provider:
            raise ValueError("Не указан провайдер.")
        with self._lock:
            if self._backend == "keyring":
                try:
                    import keyring  # type: ignore[import-not-found]

                    keyring.set_password(KEYRING_SERVICE, provider, key)
                    return
                except Exception:
                    self._backend = "file"
            entries = self._load_file()
            entries[provider] = self._encrypt(key)
            self._save_file(entries)

    def get(self, provider: str) -> str:
        provider = (provider or "").strip().lower()
        if not provider:
            return ""
        if self._backend == "keyring":
            try:
                import keyring  # type: ignore[import-not-found]

                value = keyring.get_password(KEYRING_SERVICE, provider)
                if value:
                    return value
            except Exception:
                pass
        entries = self._load_file()
        stored = entries.get(provider, "")
        return self._decrypt(stored) if stored else ""

    def delete(self, provider: str) -> bool:
        provider = provider.strip().lower()
        removed = False
        if self._backend == "keyring":
            try:
                import keyring  # type: ignore[import-not-found]

                keyring.delete_password(KEYRING_SERVICE, provider)
                removed = True
            except Exception:
                pass
        entries = self._load_file()
        if provider in entries:
            entries.pop(provider, None)
            self._save_file(entries)
            removed = True
        return removed


_DISPLAY_ALIASES: dict[str, str] = {
    "google gemini": "gemini",
    "github models": "github",
    "nvidia nim": "nvidia",
    "kilo code": "kilo",
    "z.ai": "zai",
    "ovhcloud": "",
    "cohere": "cohere",
}


def normalize_env_key(provider: str) -> str:
    raw = (provider or "").strip().lower()
    if raw in _DISPLAY_ALIASES:
        handle = _DISPLAY_ALIASES[raw]
        return _PROVIDER_KEY_ALIASES.get(handle, "") if handle else ""
    if raw in _PROVIDER_KEY_ALIASES:
        return _PROVIDER_KEY_ALIASES[raw]
    if raw.endswith("_api_key") or raw.endswith("_token"):
        return raw.upper()
    return ""


class APIKeyManager:
    """Store keys securely, expose masked values, apply them to the process env."""

    def __init__(self, store: SecureKeyStore | None = None) -> None:
        self.store = store or SecureKeyStore()

    @property
    def backend(self) -> str:
        return self.store.backend

    def set_key(self, provider: str, key: str) -> dict[str, Any]:
        clean = (key or "").strip()
        if len(clean) < 8:
            raise ValueError("API-ключ слишком короткий.")
        env_key = normalize_env_key(provider) or provider.strip().upper()
        normalized = env_key.lower().removesuffix("_api_key").removesuffix("_token")
        self.store.set(normalized, clean)
        os.environ[env_key] = clean
        return {"provider": normalized, "env_key": env_key, "masked": mask_api_key(clean), "backend": self.backend}

    def get_key(self, provider: str) -> str:
        raw = (provider or "").strip()
        if not raw:
            return ""
        env_key = normalize_env_key(raw)
        candidates = [raw.lower()]
        if env_key:
            candidates.append(env_key.lower().removesuffix("_api_key").removesuffix("_token"))
        for candidate in candidates:
            if not candidate:
                continue
            value = self.store.get(candidate)
            if value:
                return value
        return os.environ.get(env_key, "") if env_key else ""

    def has_key(self, provider: str) -> bool:
        return bool(self.get_key(provider))

    def delete_key(self, provider: str) -> bool:
        env_key = normalize_env_key(provider)
        normalized = (env_key or provider).lower().removesuffix("_api_key").removesuffix("_token")
        removed = self.store.delete(normalized)
        if env_key:
            os.environ.pop(env_key, None)
        return removed

    def list_masked(self) -> dict[str, dict[str, Any]]:
        providers = {
            "groq",
            "gemini",
            "cerebras",
            "openrouter",
            "github",
            "mistral",
            "zai",
            "cohere",
            "nvidia",
            "kilo",
            "llm7",
            "pollinations",
        }
        result: dict[str, dict[str, Any]] = {}
        for provider in sorted(providers):
            key = self.get_key(provider)
            result[provider] = {
                "present": bool(key),
                "masked": mask_api_key(key) if key else "",
                "backend": self.backend,
            }
        return result

    def apply_to_environment(self) -> int:
        applied = 0
        for provider in self.list_masked():
            key = self.get_key(provider)
            env_key = normalize_env_key(provider)
            if key and env_key:
                os.environ.setdefault(env_key, key)
                applied += 1
        return applied


PROVIDER_META: dict[str, dict[str, Any]] = {
    "Groq": {
        "docs": "https://console.groq.com/docs/rate-limits",
        "keys": "https://console.groq.com/keys",
        "notes": "Бесплатный тариф с лимитами по запросам/токенам; точные значения — в консоли Groq.",
        "coding": 85,
    },
    "Google Gemini": {
        "docs": "https://ai.google.dev/gemini-api/docs/rate-limits",
        "keys": "https://aistudio.google.com/apikey",
        "notes": "Free tier доступен через Google AI Studio; квоты зависят от модели.",
        "coding": 80,
    },
    "Cerebras": {
        "docs": "https://inference-docs.cerebras.ai/support/rate-limits",
        "keys": "https://cloud.cerebras.ai/",
        "notes": "Бесплатный уровень для разработчиков с ограничениями по RPM/TPM.",
        "coding": 82,
    },
    "OpenRouter": {
        "docs": "https://openrouter.ai/docs/api-reference/limits",
        "keys": "https://openrouter.ai/keys",
        "notes": "Модели с суффиксом :free имеют отдельные бесплатные лимиты запросов.",
        "coding": 78,
    },
    "GitHub Models": {
        "docs": "https://docs.github.com/en/github-models/use-github-models/prototyping-with-ai-models",
        "keys": "https://github.com/settings/tokens",
        "notes": "Бесплатный доступ с ограничениями rate limit для аккаунтов GitHub.",
        "coding": 76,
    },
    "Mistral": {
        "docs": "https://docs.mistral.ai/deployment/laplateforme/tier/",
        "keys": "https://console.mistral.ai/api-keys/",
        "notes": "Есть бесплатный tier La Plateforme; лимиты указаны в консоли.",
        "coding": 78,
    },
    "Z.AI": {
        "docs": "https://docs.z.ai/guides/overview/pricing",
        "keys": "https://z.ai/manage-apikey/apikey-list",
        "notes": "GLM Flash-модели доступны по бесплатному тарифу с лимитами.",
        "coding": 74,
    },
    "Cohere": {
        "docs": "https://docs.cohere.com/docs/rate-limits",
        "keys": "https://dashboard.cohere.com/api-keys",
        "notes": "Trial key даёт ограниченную бесплатную квоту.",
        "coding": 70,
    },
    "NVIDIA NIM": {
        "docs": "https://docs.nvidia.com/nim/",
        "keys": "https://build.nvidia.com/",
        "notes": "Бесплатные кредиты NVIDIA Build; не безлимитный тариф.",
        "coding": 72,
    },
    "Kilo Code": {
        "docs": "https://kilo.ai/docs",
        "keys": "https://kilo.ai/",
        "notes": "Шлюз с бесплатными моделями; ключ опционален для части моделей.",
        "coding": 72,
    },
    "LLM7.io": {
        "docs": "https://api.llm7.io/",
        "keys": "https://token.llm7.io/",
        "notes": "Публичный шлюз с бесплатными моделями и опциональным токеном.",
        "coding": 66,
    },
    "OVHcloud": {
        "docs": "https://endpoints.ai.cloud.ovh.net/",
        "keys": "",
        "notes": "Публичные бесплатные endpoints без ключа (лимиты на стороне сервиса).",
        "coding": 68,
    },
    "Pollinations": {
        "docs": "https://github.com/pollinations/pollinations/blob/master/APIDOCS.md",
        "keys": "",
        "notes": "Публичный бесплатный API без ключа; возможны очереди и лимиты.",
        "coding": 60,
    },
}


class CloudProviderManager:
    """Cloud catalog built on the real free-router nodes and live diagnostics."""

    def __init__(self, key_manager: APIKeyManager | None = None) -> None:
        self.key_manager = key_manager or APIKeyManager()
        self._quota_state: dict[str, dict[str, Any]] = {}

    def _router(self):
        return get_free_router()

    def providers(self) -> list[dict[str, Any]]:
        router = self._router()
        diagnostics = router.get_diagnostics()
        nodes = diagnostics.get("nodes") or []
        grouped: dict[str, list[dict[str, Any]]] = {}
        for node in nodes:
            grouped.setdefault(str(node.get("provider") or "Unknown"), []).append(node)
        providers: list[dict[str, Any]] = []
        for provider, items in sorted(grouped.items()):
            meta = PROVIDER_META.get(provider, {})
            auth_modes = {str(item.get("auth_mode") or "none") for item in items}
            env_keys = sorted({str(item.get("env_key") or "") for item in items if item.get("env_key")})
            env_key = env_keys[0] if env_keys else ""
            provider_key_name = env_key.lower().removesuffix("_api_key").removesuffix("_token") if env_key else ""
            has_key = self.key_manager.has_key(provider_key_name) if provider_key_name else False
            if provider_key_name and not has_key:
                has_key = any(self.key_manager.has_key(p) for p in (provider.lower(), provider_key_name))
            models = []
            last_checked = 0.0
            statuses = []
            for item in items:
                last_checked = max(last_checked, float(item.get("last_checked") or 0.0))
                statuses.append(str(item.get("unified_status") or item.get("status") or "unknown"))
                models.append(
                    {
                        "id": item.get("id"),
                        "model": item.get("model"),
                        "context_window": item.get("context_window"),
                        "max_tokens": item.get("max_tokens"),
                        "auth_mode": item.get("auth_mode"),
                        "status": item.get("unified_status") or item.get("status"),
                        "health_score": item.get("health_score"),
                        "avg_latency_ms": item.get("avg_latency_ms"),
                        "last_checked": item.get("last_checked"),
                        "has_key": item.get("has_key"),
                        "last_error": item.get("last_error"),
                    }
                )
            providers.append(
                {
                    "provider": provider,
                    "env_key": env_key,
                    "provider_key": provider_key_name or provider.lower().replace(" ", "-"),
                    "requires_key": "bearer_required" in auth_modes,
                    "auth_optional": "bearer_optional" in auth_modes,
                    "zero_auth": "none" in auth_modes,
                    "has_key": has_key,
                    "key_masked": mask_api_key(self.key_manager.get_key(provider_key_name or provider)) if has_key else "",
                    "docs_url": meta.get("docs", ""),
                    "keys_url": meta.get("keys", ""),
                    "notes": meta.get("notes", ""),
                    "free_tier": meta.get("notes", "").lower().find("бесплат") >= 0 or bool(meta),
                    "coding_score": meta.get("coding", 70),
                    "context_window": max((int(m.get("context_window") or 0) for m in models), default=0),
                    "max_tokens": max((int(m.get("max_tokens") or 0) for m in models), default=0),
                    "request_limits": "Динамические лимиты: отображаются после проверки, если провайдер их возвращает.",
                    "free_quota": self._quota_label(provider),
                    "rate_limits": "См. официальную документацию провайдера.",
                    "last_checked": last_checked or None,
                    "status": self._provider_status(statuses, has_key, "bearer_required" in auth_modes),
                    "models_count": len(models),
                    "models": sorted(models, key=lambda m: str(m.get("model") or "")),
                }
            )
        return providers

    def _quota_label(self, provider: str) -> str:
        state = self._quota_state.get(provider)
        if state:
            parts = []
            for key in ("requests", "tokens", "reset"):
                if state.get(key):
                    parts.append(f"{key}: {state[key]}")
            if parts:
                return "Из ответа API: " + ", ".join(parts)
            return "Провайдер не вернул точную квоту — смотрите консоль."
        return "Точная квота не сообщается до запроса; откройте официальную документацию."

    @staticmethod
    def _provider_status(statuses: list[str], has_key: bool, requires_key: bool) -> str:
        if requires_key and not has_key:
            return "needs_key"
        if "rate_limited" in statuses or "cooldown" in statuses:
            return "rate_limited"
        if "active" in statuses or "half_open" in statuses:
            return "active"
        if statuses and all(s == "needs_key" for s in statuses):
            return "needs_key"
        return statuses[0] if statuses else "unknown"

    def check_provider(self, provider: str, key: str | None = None, timeout: float = 15.0) -> dict[str, Any]:
        router = self._router()
        nodes = [n for n in router.catalog if n.provider.lower() == (provider or "").lower()]
        if not nodes:
            return {"ok": False, "error": f"Провайдер не найден: {provider}", "checked_at": time.time()}
        node = sorted(nodes, key=lambda n: (n.auth_mode != "none", n.priority))[0]
        supplied_key = (key or "").strip()
        effective_key = supplied_key or self.key_manager.get_key(node.env_key.lower().removesuffix("_api_key").removesuffix("_token") if node.env_key else provider)
        if node.auth_mode == "bearer_required" and not effective_key:
            return {"ok": False, "error": f"Нужен API-ключ ({node.env_key}).", "scope": "key", "checked_at": time.time()}
        headers = {"User-Agent": "VortexCode-ModelCenter/1.0", "Accept": "application/json"}
        if effective_key:
            headers["Authorization"] = f"Bearer {effective_key}"
        base = node.url.removesuffix("/chat/completions").rstrip("/")
        models_url = f"{base}/models"
        started = time.perf_counter()
        checked_at = time.time()
        try:
            response = requests.get(models_url, headers=headers, timeout=timeout)
            latency = (time.perf_counter() - started) * 1000.0
            if response.status_code in (401, 403):
                return {
                    "ok": False,
                    "status": response.status_code,
                    "error": "Ключ отклонён провайдером.",
                    "scope": "key",
                    "latency_ms": round(latency, 1),
                    "checked_at": checked_at,
                }
            if response.status_code in (402, 429):
                return {
                    "ok": False,
                    "status": response.status_code,
                    "error": "Квота или лимит запросов исчерпаны.",
                    "scope": "quota",
                    "latency_ms": round(latency, 1),
                    "checked_at": checked_at,
                }
            if response.status_code < 400:
                self._capture_quota(provider, response.headers)
                return {
                    "ok": True,
                    "status": response.status_code,
                    "latency_ms": round(latency, 1),
                    "models_url": models_url,
                    "checked_at": checked_at,
                }
            if response.status_code in (404, 405):
                test = self._test_node(node, effective_key, timeout)
                test["checked_at"] = checked_at
                return test
            return {
                "ok": False,
                "status": response.status_code,
                "error": f"HTTP {response.status_code}: {response.text[:240]}",
                "latency_ms": round(latency, 1),
                "checked_at": checked_at,
            }
        except requests.RequestException as exc:
            return {"ok": False, "error": f"Сеть/таймаут: {exc}", "scope": "network", "checked_at": checked_at}

    def check_model(self, node_id: str, key: str | None = None, timeout: float = 30.0) -> dict[str, Any]:
        router = self._router()
        node = router.resolve_node(node_id)
        if node is None:
            return {"ok": False, "error": f"Модель не найдена: {node_id}", "checked_at": time.time()}
        effective_key = (key or "").strip()
        if not effective_key and node.env_key:
            effective_key = self.key_manager.get_key(node.env_key.lower().removesuffix("_api_key").removesuffix("_token")) or self.key_manager.get_key(node.provider)
        if node.auth_mode == "bearer_required" and not effective_key:
            return {"ok": False, "error": f"Нужен API-ключ ({node.env_key}).", "scope": "key", "checked_at": time.time()}
        return self._test_node(node, effective_key, timeout)

    def _test_node(self, node: Any, key: str, timeout: float) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "User-Agent": "VortexCode-ModelCenter/1.0"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        payload = {
            "model": node.model,
            "messages": [{"role": "user", "content": "Reply with the single word OK."}],
            "max_tokens": 8,
            "temperature": 0.0,
        }
        started = time.perf_counter()
        try:
            response = requests.post(node.url, headers=headers, json=payload, timeout=timeout)
            latency = (time.perf_counter() - started) * 1000.0
            self._capture_quota(node.provider, response.headers)
            if response.status_code in (401, 403):
                return {"ok": False, "status": response.status_code, "error": "Ключ отклонён.", "scope": "key", "latency_ms": round(latency, 1)}
            if response.status_code in (402, 429):
                return {"ok": False, "status": response.status_code, "error": "Лимит/квота исчерпаны.", "scope": "quota", "latency_ms": round(latency, 1)}
            if response.status_code >= 400:
                return {"ok": False, "status": response.status_code, "error": response.text[:300], "latency_ms": round(latency, 1)}
            data = response.json()
            content = ""
            choices = data.get("choices") if isinstance(data, dict) else None
            if isinstance(choices, list) and choices:
                content = str((choices[0].get("message") or {}).get("content") or "")
            return {
                "ok": bool(content.strip()),
                "status": response.status_code,
                "latency_ms": round(latency, 1),
                "response": content[:120],
                "provider": node.provider,
                "model": node.model,
            }
        except requests.RequestException as exc:
            return {"ok": False, "error": f"Сеть/таймаут: {exc}", "scope": "network"}

    def _capture_quota(self, provider: str, headers: Any) -> None:
        def get(*names: str) -> str:
            for name in names:
                value = headers.get(name) or headers.get(name.lower())
                if value:
                    return str(value)
            return ""

        requests_left = get("x-ratelimit-remaining-requests", "ratelimit-remaining", "x-ratelimit-remaining")
        tokens_left = get("x-ratelimit-remaining-tokens")
        reset = get("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens", "ratelimit-reset")
        if requests_left or tokens_left or reset:
            self._quota_state[provider] = {
                "requests": requests_left,
                "tokens": tokens_left,
                "reset": reset,
                "updated_at": time.time(),
            }

    def quota_state(self) -> dict[str, dict[str, Any]]:
        return dict(self._quota_state)

    def provider_handle(self, provider: str) -> str:
        target = (provider or "").strip().lower()
        for node in self._router().catalog:
            if node.provider.lower() == target:
                return node.env_key or target.replace(" ", "-")
        env_key = normalize_env_key(provider)
        if env_key:
            return env_key.lower().removesuffix("_api_key").removesuffix("_token")
        return target.replace(" ", "-")

    def delete_key(self, provider: str) -> bool:
        return self.key_manager.delete_key(self.provider_handle(provider))

    def set_key(self, provider: str, key: str) -> dict[str, Any]:
        return self.key_manager.set_key(self.provider_handle(provider), key)
