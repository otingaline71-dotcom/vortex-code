"""Model discovery for user-supplied OpenAI-compatible endpoints."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import requests

from .custom_providers import _validate_url


def discover_openai_models(
    base_url: str,
    api_key: str = "",
    *,
    timeout: float = 12.0,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Fetch model IDs from an OpenAI-compatible ``/models`` endpoint.

    The key is sent only in the Authorization header and is never included in
    exceptions or returned model data.
    """

    clean_url = _validate_url(base_url)
    parsed = urlparse(clean_url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Base URL не должен содержать логин, пароль, query или fragment.")

    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")]
    if path.endswith("/models"):
        models_path = path
    elif path.endswith("/v1"):
        models_path = f"{path}/models"
    else:
        models_path = f"{path}/v1/models" if path else "/v1/models"
    models_url = parsed._replace(path=models_path, query="", fragment="").geturl()

    headers = {
        "Accept": "application/json",
        "User-Agent": "VortexCode-ModelDiscovery/1.0",
    }
    key = (api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"

    try:
        response = requests.get(
            models_url,
            headers=headers,
            timeout=max(1.0, min(float(timeout), 30.0)),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"Не удалось подключиться к endpoint моделей: {exc}") from exc

    if response.status_code in (401, 403):
        raise ValueError("Провайдер отклонил API-ключ.")
    if response.status_code != 200:
        raise RuntimeError(f"Endpoint моделей вернул HTTP {response.status_code}.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ValueError("Провайдер вернул невалидный JSON для списка моделей.") from exc

    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = payload.get("data") or payload.get("models") or payload.get("results") or []
    else:
        rows = []
    if not isinstance(rows, list):
        raise ValueError("Неожиданный формат списка моделей.")

    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if isinstance(row, str):
            model_id = row.strip()
            details: dict[str, Any] = {}
        elif isinstance(row, dict):
            details = row
            model_id = str(row.get("id") or row.get("model") or row.get("name") or "").strip()
        else:
            continue
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        try:
            context_window = int(details.get("context_length") or details.get("context_window") or 0)
        except (TypeError, ValueError):
            context_window = 0
        models.append(
            {
                "id": model_id[:240],
                "owned_by": str(details.get("owned_by") or details.get("provider") or "")[:120],
                "context_window": context_window,
            }
        )
        if len(models) >= max(1, min(int(limit), 500)):
            break
    if not models:
        raise ValueError("Endpoint не вернул ни одной модели с ID.")
    return models
