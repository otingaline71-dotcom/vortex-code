from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from vortexcode.model_center.center import AIModelCenter
from vortexcode.model_center.discovery import discover_openai_models
from vortexcode.model_center.registry import ModelRegistry, RegisteredModel
from vortexcode.model_center.settings import SettingsStore


def test_discovers_and_deduplicates_models_without_returning_api_key() -> None:
    response = Mock(status_code=200)
    response.json.return_value = {
        "data": [
            {"id": "vendor/model-a", "owned_by": "vendor", "context_length": 64000},
            {"id": "vendor/model-b"},
            {"id": "vendor/model-a"},
        ]
    }

    with patch("vortexcode.model_center.discovery.requests.get", return_value=response) as get:
        models = discover_openai_models(
            "https://api.example.com/v1",
            "secret-test-key",
        )

    get.assert_called_once()
    request = get.call_args.kwargs
    assert get.call_args.args[0] == "https://api.example.com/v1/models"
    assert request["headers"]["Authorization"] == "Bearer secret-test-key"
    assert [model["id"] for model in models] == ["vendor/model-a", "vendor/model-b"]
    assert models[0]["context_window"] == 64000
    assert "secret-test-key" not in repr(models)


def test_discovery_rejects_plain_http_for_external_hosts() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        discover_openai_models("http://api.example.com/v1", "secret-test-key")


def test_discovery_reports_rejected_api_key_without_echoing_it() -> None:
    response = Mock(status_code=401)
    with patch("vortexcode.model_center.discovery.requests.get", return_value=response):
        with pytest.raises(ValueError, match="отклонил API-ключ") as exc:
            discover_openai_models("https://api.example.com/v1", "secret-test-key")
    assert "secret-test-key" not in str(exc.value)


def test_reasoning_preference_is_persisted_per_model(tmp_path) -> None:
    center = object.__new__(AIModelCenter)
    center.registry = ModelRegistry(tmp_path / "models.json")
    center.settings_store = SettingsStore(tmp_path / "settings.json")
    center.add_event = lambda *_args, **_kwargs: None
    center.registry.add(
        RegisteredModel(
            id="local:test-model",
            name="Test model",
            source="local",
            status="ready",
            availability="available",
        )
    )

    center.set_model_reasoning_level("local:test-model", "high")

    assert center.model_reasoning_level("local:test-model") == "high"
    assert center.model_reasoning_level("local:other") == "medium"
    assert center.settings_store.load().extra["model_reasoning_levels"] == {
        "local:test-model": "high"
    }


def test_reasoning_profiles_have_global_fallback_and_per_pool_values(tmp_path) -> None:
    center = object.__new__(AIModelCenter)
    center.registry = ModelRegistry(tmp_path / "models.json")
    center.settings_store = SettingsStore(tmp_path / "settings.json")
    center.add_event = lambda *_args, **_kwargs: None

    center.set_model_reasoning_level("pool:openrouter:free-model", "low")

    assert center.model_reasoning_level("pool:openrouter:free-model") == "low"
    assert center.model_reasoning_level("pool:another-model") == "medium"


def test_per_model_reasoning_is_used_for_chat_requests(tmp_path) -> None:
    center = object.__new__(AIModelCenter)
    center.registry = ModelRegistry(tmp_path / "models.json")
    center.settings_store = SettingsStore(tmp_path / "settings.json")
    center.add_event = lambda *_args, **_kwargs: None
    model = RegisteredModel(
        id="local:test-model",
        name="Test model",
        source="local",
        status="ready",
        availability="available",
        context_window=8192,
    )
    center.registry.add(model)
    center.set_model_reasoning_level(model.id, "high")

    class Provider:
        received = None

        def chat(self, messages, **params):
            self.received = (messages, params)
            return SimpleNamespace(
                content="done",
                provider="test",
                model="test-model",
                usage={},
                latency_ms=1,
            )

    provider = Provider()
    center.provider_for = lambda _model: (provider, "", False)
    response = center.chat([{"role": "user", "content": "hello"}], model_id=model.id)

    assert response["content"] == "done"
    assert provider.received[1]["reasoning_level"] == "high"
    assert "Reasoning effort: HIGH" in provider.received[0][0]["content"]
