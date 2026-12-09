"""Tests for Free LLM router reliability fixes (no network)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.bridge.free_llm_router import (
    DEFAULT_FREE_LLM_CATALOG,
    FreeLLMRouter,
    LLMHTTPError,
    _parse_retry_after,
)


class TestErrorClassification(unittest.TestCase):
    def test_retry_after_parsing(self) -> None:
        self.assertEqual(_parse_retry_after({"Retry-After": "42"}), 42.0)
        self.assertIsNone(_parse_retry_after({}))
        self.assertIsNone(_parse_retry_after({"Retry-After": "not-a-number"}))

    def test_scope_and_cooldown(self) -> None:
        cases = {
            429: "provider",
            401: "key",
            403: "key",
            404: "model",
            400: "model",
            500: "provider",
        }
        for code, scope in cases.items():
            exc = LLMHTTPError(code, "err")
            self.assertEqual(FreeLLMRouter._error_scope(exc), scope, code)

    def test_429_uses_retry_after(self) -> None:
        seconds, reason = FreeLLMRouter._classify_error_cooldown(
            LLMHTTPError(429, "rate limit", retry_after=33)
        )
        self.assertEqual(seconds, 33)
        self.assertIn("429", reason)

    def test_402_is_rate_like(self) -> None:
        seconds, reason = FreeLLMRouter._classify_error_cooldown(LLMHTTPError(402, "quota"))
        self.assertLess(seconds, 200)
        self.assertIn("402", reason)


class TestCatalogSanity(unittest.TestCase):
    def test_no_known_dead_models(self) -> None:
        ids = {n.id for n in DEFAULT_FREE_LLM_CATALOG}
        urls = {n.url for n in DEFAULT_FREE_LLM_CATALOG}
        models = {n.model for n in DEFAULT_FREE_LLM_CATALOG}
        # Dead endpoints/ids discovered by live probing (401 paid / 404 missing).
        self.assertNotIn("cohere/north-mini-code:free", models)
        self.assertNotIn("openrouter/free", models)
        self.assertNotIn("qwen/qwen3.8-27b", models)
        # LLM7 no longer exposes codestral (400 model_unavailable); Mistral still does.
        llm7_models = {n.model for n in DEFAULT_FREE_LLM_CATALOG if n.provider == "LLM7.io"}
        self.assertNotIn("codestral-latest", llm7_models)
        self.assertTrue(llm7_models)
        self.assertFalse(any("gen.pollinations.ai" in u for u in urls))
        self.assertFalse(any("models.inference.ai.azure.com" in u for u in urls))
        self.assertIn("github:gpt-4o-mini", ids)

    def test_zero_auth_nodes_present(self) -> None:
        zero = [n for n in DEFAULT_FREE_LLM_CATALOG if n.auth_mode == "none"]
        self.assertGreaterEqual(len(zero), 3)

    def test_no_fake_anonymous_token(self) -> None:
        router = FreeLLMRouter(state_file=Path(tempfile.mkdtemp()) / "s.json")
        opt = next(n for n in router.catalog if n.auth_mode == "bearer_optional")
        headers = router._build_headers(opt)
        self.assertNotIn("Authorization", headers)


class TestFailoverAndStatus(unittest.TestCase):
    def _router(self) -> FreeLLMRouter:
        return FreeLLMRouter(state_file=Path(tempfile.mkdtemp()) / "s.json")

    def test_failover_on_429_to_next_provider(self) -> None:
        router = self._router()
        proxy_ok = {
            "choices": [{"message": {"role": "assistant", "content": "ok-fallback"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }
        resp_429 = MagicMock(status_code=429, text="rate limit", headers={"Retry-After": "5"}, content=b"")
        resp_200 = MagicMock(
            status_code=200,
            text=__import__("json").dumps(proxy_ok),
            content=__import__("json").dumps(proxy_ok).encode(),
            headers={"Content-Type": "application/json"},
        )
        with patch(
            "vortexcode.bridge.free_llm_router._HTTP_SESSION.post",
            side_effect=[resp_429, resp_200],
        ):
            res = router.chat_completion(
                [{"role": "user", "content": "hi"}], stream=False
            )
        self.assertEqual(res["content"], "ok-fallback")
        # The failed node must have a cooldown recorded (~Retry-After).
        self.assertTrue(router._cooldowns)

    def test_401_blocks_provider_and_moves_on(self) -> None:
        router = self._router()
        ok_payload = {
            "choices": [{"message": {"role": "assistant", "content": "survived"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        resp_401 = MagicMock(status_code=401, text="invalid key", headers={}, content=b"")
        resp_200 = MagicMock(
            status_code=200,
            text=__import__("json").dumps(ok_payload),
            content=__import__("json").dumps(ok_payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with patch(
            "vortexcode.bridge.free_llm_router._HTTP_SESSION.post",
            side_effect=[resp_401, resp_200],
        ):
            res = router.chat_completion(
                [{"role": "user", "content": "hi"}], stream=False
            )
        self.assertEqual(res["content"], "survived")

    def test_all_fail_reports_real_reasons_not_overload(self) -> None:
        router = self._router()
        resp_500 = MagicMock(status_code=500, text="boom", headers={}, content=b"")
        with patch(
            "vortexcode.bridge.free_llm_router._HTTP_SESSION.post",
            return_value=resp_500,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                router.chat_completion([{"role": "user", "content": "hi"}], stream=False)
        msg = str(ctx.exception)
        self.assertIn("HTTP 500", msg)
        self.assertNotIn("перегруз", msg.lower())

    def test_pool_retry_after_full_rate_limit(self) -> None:
        import json

        router = self._router()
        state = {"n": 0}
        ok = {
            "choices": [{"message": {"role": "assistant", "content": "done-after-wait"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

        def fake_post(*_a, **_k):
            state["n"] += 1
            r = MagicMock()
            r.encoding = "utf-8"
            if state["n"] <= 6:
                r.status_code = 429
                r.text = "rate limit"
                r.headers = {"Retry-After": "5"}
                r.content = b"rate limit"
            else:
                r.status_code = 200
                r.text = json.dumps(ok)
                r.content = json.dumps(ok).encode()
                r.headers = {"Content-Type": "application/json"}
            return r

        with patch("vortexcode.bridge.free_llm_router._HTTP_SESSION.post", side_effect=fake_post), patch(
            "vortexcode.bridge.free_llm_router.time.sleep", lambda _s: None
        ):
            res = router.chat_completion([{"role": "user", "content": "hi"}], stream=False)
        self.assertEqual(res["content"], "done-after-wait")
        self.assertGreater(state["n"], 6)

    def test_status_rows_have_required_fields(self) -> None:
        router = self._router()
        rows = router.list_nodes_status()
        self.assertTrue(rows)
        row = rows[0]
        for field in ("id", "provider", "model", "url", "unified_status", "has_key", "last_checked"):
            self.assertIn(field, row)

    def test_app_works_without_any_keys(self) -> None:
        router = self._router()
        rows = router.list_nodes_status()
        needs_key = [r for r in rows if r["unified_status"] == "needs_key"]
        active = [r for r in rows if r["unified_status"] == "active"]
        self.assertTrue(needs_key, "keyed providers must show needs_key")
        self.assertTrue(active, "zero-auth providers must be usable without keys")


if __name__ == "__main__":
    unittest.main()
