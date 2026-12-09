"""Model testing system: a model becomes Ready only after real checks pass."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from . import paths

GGUF_MAGIC = b"GGUF"


class ModelTestingSystem:
    def __init__(self, center: Any) -> None:
        self.center = center
        self._lock = threading.Lock()

    def history(self, limit: int = 100) -> list[dict[str, Any]]:
        path = paths.test_history_file()
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
        except OSError:
            return []
        rows = []
        for line in lines:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        return list(reversed(rows))

    def _record(self, model_id: str, result: dict[str, Any]) -> dict[str, Any]:
        payload = {"model_id": model_id, "checked_at": time.time(), **result}
        try:
            path = paths.test_history_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock, open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass
        return payload

    def test(self, model_id: str) -> dict[str, Any]:
        model = self.center.registry.get(model_id)
        if model is None:
            result = self._record(model_id, {"ok": False, "checks": [], "error": "Модель не найдена в реестре."})
            return result
        if model.source == "local":
            result = self._test_local(model)
        elif model.source == "cloud":
            result = self._test_cloud(model)
        elif model.source == "colab":
            result = self._test_colab(model)
        elif model.source == "notebook":
            result = self._test_notebook(model)
        elif model.source == "free-router":
            result = self._test_free_router(model)
        else:
            result = {"ok": False, "checks": [], "error": f"Неизвестный источник: {model.source}"}
        result = self._record(model.id, result)
        ok = bool(result.get("ok"))
        self.center.registry.update_status(
            model.id,
            "ready" if ok else ("installed" if result.get("runtime_missing") else "error"),
            availability="available" if ok else "unavailable",
            error="" if ok else str(result.get("error") or "Тест не пройден."),
            last_test={k: v for k, v in result.items() if k != "model_id"},
        )
        self.center.add_event(
            "test",
            f"{model.name}: {'тест пройден' if ok else 'тест не пройден'}",
            "success" if ok else "error",
        )
        return result

    def _test_local(self, model: Any) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []

        def check(name: str, ok: bool, detail: str = "") -> bool:
            checks.append({"name": name, "ok": bool(ok), "detail": detail})
            return ok

        path = Path(model.path or "")
        if not check("file", path.is_file(), str(path)):
            return {"ok": False, "checks": checks, "error": "Файл модели отсутствует."}
        size = path.stat().st_size
        check("size", size > 1024 * 1024, f"{size / 1024**3:.2f} ГБ")
        try:
            with open(path, "rb") as handle:
                magic = handle.read(4)
        except OSError as exc:
            return {"ok": False, "checks": checks, "error": f"Не удалось прочитать файл: {exc}"}
        if not check("format", magic == GGUF_MAGIC, "GGUF magic"):
            return {"ok": False, "checks": checks, "error": "Неверный формат файла (не GGUF)."}
        compat = model.config.get("compatibility") or {}
        check(
            "memory",
            bool(model.config.get("compatibility_ok", True)),
            compat.get("reason", "Оценка памяти выполнена при установке."),
        )
        provider, error, runtime_missing = self.center.provider_for(model)
        if provider is None:
            return {
                "ok": False,
                "checks": checks,
                "error": error,
                "runtime_missing": runtime_missing,
            }
        if not check("backend", True, model.config.get("engine", "local")):
            return {"ok": False, "checks": checks, "error": "Локальный backend недоступен."}
        test = provider.test()
        if not check("generation", bool(test.get("ok")), str(test.get("error") or test.get("response"))[:200]):
            return {"ok": False, "checks": checks, "error": test.get("error") or "Генерация не удалась.", "runtime_missing": runtime_missing}
        check("response", bool(str(test.get("response") or "").strip()))
        second = provider.test("Reply with the number 2.")
        check("stability", bool(second.get("ok")), str(second.get("error") or "")[:160])
        ok = all(item["ok"] for item in checks)
        if ok:
            self.center.registry.update_status(model.id, availability="available", config={"endpoint": getattr(provider, "endpoint", model.config.get("endpoint", ""))})
        return {
            "ok": ok,
            "checks": checks,
            "latency_ms": test.get("latency_ms"),
            "response": test.get("response", "")[:300],
            "error": "" if ok else "Один или несколько тестов не прошли.",
            "runtime_missing": runtime_missing,
        }

    def _test_cloud(self, model: Any) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        provider_name = model.config.get("provider") or model.provider
        node_id = model.config.get("node_id", "")
        check = self.center.cloud.check_model(node_id) if node_id else self.center.cloud.check_provider(provider_name)
        checks.append({"name": "connection", "ok": bool(check.get("ok")), "detail": str(check.get("error") or check.get("response") or "OK")[:240]})
        if not check.get("ok"):
            return {"ok": False, "checks": checks, "error": check.get("error") or "Проверка соединения не прошла."}
        provider, error, _ = self.center.provider_for(model, start_local=False)
        if provider is None:
            return {"ok": False, "checks": checks, "error": error}
        test = provider.test()
        checks.append({"name": "generation", "ok": bool(test.get("ok")), "detail": str(test.get("error") or test.get("response") or "")[:240]})
        return {
            "ok": bool(test.get("ok")),
            "checks": checks,
            "latency_ms": test.get("latency_ms"),
            "response": test.get("response", "")[:300],
            "error": "" if test.get("ok") else test.get("error", "Тестовый запрос не прошёл."),
        }

    def _test_colab(self, model: Any) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        session = model.config.get("session", "")
        status = self.center.colab.auth_status()
        checks.append({"name": "auth", "ok": status.get("authenticated") is not False, "detail": str(status.get("reason") or status.get("output") or "")[:200]})
        checks.append({"name": "session", "ok": bool(session), "detail": session})
        provider, error, _ = self.center.provider_for(model, start_local=False)
        if provider is None:
            return {"ok": False, "checks": checks, "error": error}
        test = provider.test()
        checks.append({"name": "generation", "ok": bool(test.get("ok")), "detail": str(test.get("error") or test.get("response") or "")[:240]})
        if not test.get("ok"):
            error_text = str(test.get("error") or "")
            checker = getattr(self.center, "_looks_like_lost_colab", None)
            marker = getattr(self.center, "_mark_colab_lost", None)
            if checker is not None and marker is not None and checker(error_text):
                marker(model, RuntimeError(error_text))
        return {
            "ok": bool(test.get("ok")),
            "checks": checks,
            "latency_ms": test.get("latency_ms"),
            "response": test.get("response", "")[:300],
            "error": "" if test.get("ok") else test.get("error", "Удалённая генерация не прошла."),
        }

    def _test_notebook(self, model: Any) -> dict[str, Any]:
        provider, error, _ = self.center.provider_for(model, start_local=False)
        if provider is None:
            return {"ok": False, "checks": [], "error": error}
        test = provider.test()
        return {"ok": bool(test.get("ok")), "checks": [{"name": "generation", "ok": bool(test.get("ok")), "detail": str(test.get("error") or "")}], **test}

    def _test_free_router(self, model: Any) -> dict[str, Any]:
        provider, error, _ = self.center.provider_for(model, start_local=False)
        if provider is None:
            return {"ok": False, "checks": [], "error": error}
        test = provider.test()
        return {"ok": bool(test.get("ok")), "checks": [{"name": "free-pool", "ok": bool(test.get("ok")), "detail": str(test.get("error") or test.get("response") or "")[:240]}], **test}
