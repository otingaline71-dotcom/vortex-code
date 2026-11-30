"""
Unified OpenAI-Compatible Local Proxy Gateway & Modular Router Plugin (OmniRoute + freellmapi pattern).

Unifies:
- Tier 1: Active Google Colab GPU / local Ollama node (`ColabBridgeManager`)
- Tier 2: Keyed Free-Tier Providers (`Groq`, `Gemini`, `Cerebras`, `OpenRouter`, `GitHub Models`, etc.)
- Tier 3: Zero-Auth Public Pool (`Kilo`, `OVHcloud`, `LLM7.io`, `Pollinations`)

Exposes `/v1/models` and `/v1/chat/completions` (both JSON and SSE streaming) plus `LLMRouterPlugin`.
"""

from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from typing import Any, Iterator

from vortexcode.bridge.colab_connector import ColabBridgeManager
from vortexcode.bridge.free_llm_router import FreeLLMRouter, get_free_router
from vortexcode.plugins.base import RouterPluginConfig, VortexPlugin


class UnifiedLLMProxy:
    """Multi-tier OpenAI-compatible proxy gateway combining Colab GPU + FreeLLMRouter."""

    def __init__(
        self,
        colab_manager: ColabBridgeManager | None = None,
        router: FreeLLMRouter | None = None,
        config: RouterPluginConfig | None = None,
    ) -> None:
        self.colab = colab_manager or ColabBridgeManager()
        self.router = router or get_free_router()
        self.config = config or RouterPluginConfig()
        self.router.circuit_breaker_threshold = max(1, int(self.config.circuit_breaker_threshold))
        if self.config.strategy:
            try:
                self.router.set_strategy(self.config.strategy)
            except Exception:
                pass
        self._proxy_requests = 0

    def list_models(self) -> dict[str, Any]:
        """Return OpenAI-compatible `/v1/models` payload across all tiers."""
        models: list[dict[str, Any]] = []
        colab_status = self.colab.get_status()
        colab_url = str(colab_status.get("colab_tunnel_url") or "").strip()
        if colab_url and colab_url.lower() not in ("auto", "free", "pool") and colab_url.startswith(("http://", "https://")):
            models.append(
                {
                    "id": f"colab:{colab_status.get('model_name') or 'huihui-coder:latest'}",
                    "object": "model",
                    "owned_by": "google-colab-gpu",
                    "tier": 1,
                    "status": "active" if colab_status.get("connected") else "unreachable",
                }
            )
        for row in self.router.list_nodes_status():
            models.append(
                {
                    "id": row["id"],
                    "object": "model",
                    "owned_by": row["provider"],
                    "tier": row["tier"],
                    "context_window": row["context_window"],
                    "status": row["status"],
                    "circuit_state": row["circuit_state"],
                    "health_score": row["health_score"],
                }
            )
        return {"object": "list", "data": models}

    def chat_completions(self, payload: dict[str, Any], timeout: int = 90) -> dict[str, Any]:
        """Route a non-streaming `/v1/chat/completions` call across Tier 1 -> Tier 2 -> Tier 3."""
        self._proxy_requests += 1
        req = dict(payload)
        req["stream"] = False
        pref_model = str(req.get("model") or "").strip()

        # Explicit router node or non-colab auto mode routes directly through FreeLLMRouter if requested
        if pref_model and pref_model not in ("default", "auto") and not pref_model.startswith("colab:"):
            if self.router.resolve_node(pref_model) is not None:
                return self._call_router_json(req, pref_model)

        # Tier 1: Colab GPU (ColabBridgeManager automatically falls back to FreeLLMRouter if offline/auto)
        return self.colab.forward_chat_completion(req, timeout=timeout)

    def _call_router_json(self, payload: dict[str, Any], preferred_model: str | None = None) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        temp = float(payload.get("temperature", 0.15))
        max_tok = int(payload.get("max_tokens", 4096))
        res = self.router.chat_completion(
            msgs,
            temperature=temp,
            max_tokens=max_tok,
            preferred_model=preferred_model,
            stream=False,
        )
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": res["model"],
            "node_id": res["node_id"],
            "provider": res["provider"],
            "latency_ms": res.get("latency_ms", 0.0),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": res["content"]},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": res.get("prompt_tokens", 0),
                "completion_tokens": res.get("completion_tokens", 0),
            },
        }

    def stream_chat_completions(self, payload: dict[str, Any]) -> Iterator[str]:
        """Yield OpenAI-compatible Server-Sent Events (`data: {...}\\n\\n`) with automatic fallback."""
        self._proxy_requests += 1
        msgs = payload.get("messages") or []
        temp = float(payload.get("temperature", 0.15))
        max_tok = int(payload.get("max_tokens", 4096))
        pref_m = str(payload.get("model") or "").strip()
        if pref_m in ("", "default", "auto", "huihui-coder:latest", "huihui-qwen:latest"):
            pref_m = ""

        # If Colab is actively configured and not overridden, try Colab forward first and emit single SSE chunk
        colab_url = str(self.colab.state.colab_tunnel_url or "").strip()
        if (
            not pref_m
            and colab_url
            and colab_url.lower() not in ("auto", "free", "pool")
            and colab_url.startswith(("http://", "https://"))
        ):
            res = self.chat_completions({**payload, "stream": False})
            content = (
                ((res.get("choices") or [{}])[0].get("message") or {}).get("content")
                or str(res.get("error") or "")
            )
            cid = res.get("id") or f"chatcmpl-{uuid.uuid4().hex[:8]}"
            chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": res.get("model", self.colab.state.model_name),
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
            return

        token_q: queue.Queue[tuple[str, Any]] = queue.Queue()
        stop_ev = threading.Event()
        cid = f"chatcmpl-{uuid.uuid4().hex[:8]}"

        def _run() -> None:
            try:
                res = self.router.chat_completion(
                    msgs,
                    temperature=temp,
                    max_tokens=max_tok,
                    preferred_model=pref_m or None,
                    stream=True,
                    stop_event=stop_ev,
                    on_token=lambda t: token_q.put(("tok", t)),
                )
                token_q.put(("done", res))
            except Exception as exc:
                token_q.put(("err", str(exc)))

        threading.Thread(target=_run, daemon=True).start()

        while True:
            kind, val = token_q.get()
            if kind == "tok":
                chunk = {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": pref_m or "auto",
                    "choices": [{"index": 0, "delta": {"content": val}, "finish_reason": None}],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            elif kind == "done":
                chunk = {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": val.get("model", pref_m or "auto"),
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                break
            elif kind == "err":
                err_chunk = {"error": {"message": str(val), "type": "proxy_error"}}
                yield f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                break

    def get_dashboard_state(self) -> dict[str, Any]:
        diag = self.router.get_diagnostics()
        return {
            **diag,
            "proxy_requests": self._proxy_requests,
            "colab": self.colab.get_status(),
            "proxy_enabled": self.config.expose_openai_proxy,
        }


class LLMRouterPlugin(VortexPlugin):
    """Modular OmniRoute + freellmapi LLM Router & Proxy Gateway plugin."""

    name = "llm_router"
    title = "Free LLM Router & Proxy Gateway"
    version = "1.1.0"
    source_reference = "OmniRoute + freellmapi"
    description = "Единый OpenAI-шлюз, пул ключей, Circuit Breaker, стратегии роутинга и обновление каталога."

    def __init__(self, config: RouterPluginConfig | None = None) -> None:
        self.config = config or RouterPluginConfig()
        super().__init__(enabled=self.config.enabled)

    def set_enabled(self, enabled: bool) -> None:
        super().set_enabled(enabled)
        self.config.enabled = bool(enabled)

    def get_commands(self) -> dict[str, Any]:
        return {
            "router_status": self._cmd_router_status,
            "router_refresh": self._cmd_router_refresh,
            "router_strategy": self._cmd_router_strategy,
        }

    @staticmethod
    def _cmd_router_status(args: list[str], raw_action: str, env: Any) -> str:
        diag = get_free_router().get_diagnostics()
        lines = [
            f"=== 🌐 Free LLM Router ({diag['strategy']} | preferred={diag['preferred_model']}) ===",
            f"Active: {diag['active_nodes']} | Cooldown: {diag['cooldown_nodes']} | Needs Key: {diag['needs_key_nodes']}",
        ]
        for row in diag["nodes"][:16]:
            lines.append(
                f"  T{row['tier']} {row['id']} [{row['status']}/{row['circuit_state']}] "
                f"health={row['health_score']} lat={row['avg_latency_ms']}ms ok={row['ok']} fail={row['fail']}"
            )
        return "\n".join(lines)

    @staticmethod
    def _cmd_router_refresh(args: list[str], raw_action: str, env: Any) -> str:
        res = get_free_router().refresh_catalog(force=True)
        return (
            f"🔄 Catalog refresh: added={res.get('added', 0)}, total={res.get('total_nodes', 0)}, "
            f"sources={res.get('sources_ok', [])}"
        )

    @staticmethod
    def _cmd_router_strategy(args: list[str], raw_action: str, env: Any) -> str:
        if not args:
            return f"Current routing strategy: {get_free_router().get_strategy()}"
        return get_free_router().set_strategy(args[0])
