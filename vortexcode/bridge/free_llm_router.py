"""
Multi-Provider Free LLM API Router & Automatic Failover Pool for VortexCode.

Curated from:
- https://github.com/mnfst/awesome-free-llm-apis
- https://github.com/public-apis/public-apis

Zero-Auth (works immediately without API keys or credit cards):
- Pollinations OpenAI Gateway (deepseek/deepseek-v4-flash, openai/gpt-5.6-luna, etc.)
- Kilo Code Free Gateway (cohere/north-mini-code:free, nvidia/nemotron-3-ultra-550b-a55b:free, etc.)
- LLM7.io Free Gateway (codestral-latest, gpt-oss:20b)
- OVHcloud AI Endpoints (Qwen3.8-27B, Qwen3.5-397B-A17B, gpt-oss-120b, Meta-Llama-3_3-70B-Instruct)

Optional Free-Tier Keyed Providers (automatically promoted to top priority when key is set):
- Groq, Google Gemini, OpenRouter Free, Z.AI (Zhipu), Cohere, NVIDIA NIM
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import threading
import time
from typing import Any, Callable

import requests

from vortexcode import REPO_ROOT

STATE_FILE = REPO_ROOT / ".vortex_memory" / "free_llm_state.json"

_STATE_LOCK = threading.Lock()
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.headers.update(
    {
        "Content-Type": "application/json",
        "User-Agent": "VortexCode/1.0 (Linux; FreeLLMRouter)",
    }
)


@dataclass(frozen=True)
class FreeLLMNode:
    """Single model endpoint inside the multi-provider free LLM pool."""

    id: str
    provider: str
    model: str
    url: str
    auth_mode: str = "none"  # "none" | "bearer_optional" | "bearer_required"
    env_key: str = ""
    priority: int = 10
    context_window: int = 128000
    max_tokens: int = 8192
    supports_streaming: bool = True
    cooldown_seconds: int = 75


# Ordered by coding capability, reliability, and speed
DEFAULT_FREE_LLM_CATALOG: tuple[FreeLLMNode, ...] = (
    # --- Optional Keyed Free-Tier Providers (promoted when API key is configured) ---
    FreeLLMNode(
        id="groq:qwen3.8-27b",
        provider="Groq",
        model="qwen/qwen3.8-27b",
        url="https://api.groq.com/openai/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="GROQ_API_KEY",
        priority=1,
        context_window=131072,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="groq:gpt-oss-120b",
        provider="Groq",
        model="openai/gpt-oss-120b",
        url="https://api.groq.com/openai/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="GROQ_API_KEY",
        priority=2,
        context_window=131072,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="gemini:2.5-flash",
        provider="Google Gemini",
        model="gemini-2.5-flash",
        url="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        auth_mode="bearer_required",
        env_key="GEMINI_API_KEY",
        priority=3,
        context_window=1048576,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="openrouter:north-mini-code",
        provider="OpenRouter",
        model="cohere/north-mini-code:free",
        url="https://openrouter.ai/api/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="OPENROUTER_API_KEY",
        priority=4,
        context_window=256000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="openrouter:gemma-4-31b",
        provider="OpenRouter",
        model="google/gemma-4-31b-it:free",
        url="https://openrouter.ai/api/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="OPENROUTER_API_KEY",
        priority=5,
        context_window=262144,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="openrouter:free",
        provider="OpenRouter",
        model="openrouter/free",
        url="https://openrouter.ai/api/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="OPENROUTER_API_KEY",
        priority=6,
        context_window=128000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="zai:glm-4.7-flash",
        provider="Z.AI",
        model="glm-4.7-flash",
        url="https://api.z.ai/api/paas/v4/chat/completions",
        auth_mode="bearer_required",
        env_key="ZAI_API_KEY",
        priority=7,
        context_window=200000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="cohere:command-a",
        provider="Cohere",
        model="command-a-03-2025",
        url="https://api.cohere.ai/compatibility/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="COHERE_API_KEY",
        priority=8,
        context_window=256000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="nvidia:nemotron-3-ultra",
        provider="NVIDIA NIM",
        model="nvidia/nemotron-3-ultra-550b-a55b",
        url="https://integrate.api.nvidia.com/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="NVIDIA_API_KEY",
        priority=9,
        context_window=1048576,
        max_tokens=8192,
    ),
    # --- Zero-Auth Public LLM Pool (active immediately without any API key) ---
    FreeLLMNode(
        id="kilo:cohere-north-mini-code",
        provider="Kilo Code",
        model="cohere/north-mini-code:free",
        url="https://api.kilo.ai/api/gateway/chat/completions",
        auth_mode="bearer_optional",
        env_key="KILO_API_KEY",
        priority=10,
        context_window=256000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="kilo:nemotron-3-ultra-550b",
        provider="Kilo Code",
        model="nvidia/nemotron-3-ultra-550b-a55b:free",
        url="https://api.kilo.ai/api/gateway/chat/completions",
        auth_mode="bearer_optional",
        env_key="KILO_API_KEY",
        priority=11,
        context_window=1048576,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="ovh:qwen3.8-27b",
        provider="OVHcloud",
        model="Qwen3.8-27B",
        url="https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions",
        auth_mode="none",
        priority=12,
        context_window=262144,
        max_tokens=8192,
        supports_streaming=False,
        cooldown_seconds=35,
    ),
    FreeLLMNode(
        id="llm7:codestral",
        provider="LLM7.io",
        model="codestral-latest",
        url="https://api.llm7.io/v1/chat/completions",
        auth_mode="bearer_optional",
        env_key="LLM7_API_KEY",
        priority=13,
        context_window=32768,
        max_tokens=4096,
    ),
    FreeLLMNode(
        id="kilo:nemotron-3.5-lightning",
        provider="Kilo Code",
        model="nvidia/nemotron-3.5-lightning:free",
        url="https://api.kilo.ai/api/gateway/chat/completions",
        auth_mode="bearer_optional",
        env_key="KILO_API_KEY",
        priority=14,
        context_window=1048576,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="ovh:gpt-oss-120b",
        provider="OVHcloud",
        model="gpt-oss-120b",
        url="https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions",
        auth_mode="none",
        priority=15,
        context_window=131072,
        max_tokens=8192,
        supports_streaming=False,
        cooldown_seconds=35,
    ),
    FreeLLMNode(
        id="ovh:llama-3.3-70b",
        provider="OVHcloud",
        model="Meta-Llama-3_3-70B-Instruct",
        url="https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions",
        auth_mode="none",
        priority=16,
        context_window=131072,
        max_tokens=4096,
        supports_streaming=False,
        cooldown_seconds=35,
    ),
    FreeLLMNode(
        id="kilo:auto-free",
        provider="Kilo Code",
        model="kilo-auto/free",
        url="https://api.kilo.ai/api/gateway/chat/completions",
        auth_mode="bearer_optional",
        env_key="KILO_API_KEY",
        priority=17,
        context_window=256000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="pollinations:openai-fast",
        provider="Pollinations",
        model="openai-fast",
        url="https://text.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=18,
        context_window=128000,
        max_tokens=4096,
    ),
    FreeLLMNode(
        id="pollinations:gpt-5.4-nano",
        provider="Pollinations",
        model="openai/gpt-5.4-nano",
        url="https://gen.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=19,
        context_window=400000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="llm7:gpt-oss-20b",
        provider="LLM7.io",
        model="gpt-oss:20b",
        url="https://api.llm7.io/v1/chat/completions",
        auth_mode="bearer_optional",
        env_key="LLM7_API_KEY",
        priority=20,
        context_window=128000,
        max_tokens=4096,
    ),
    FreeLLMNode(
        id="ovh:qwen3.5-397b",
        provider="OVHcloud",
        model="Qwen3.5-397B-A17B",
        url="https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions",
        auth_mode="none",
        priority=21,
        context_window=262144,
        max_tokens=8192,
        supports_streaming=False,
        cooldown_seconds=35,
    ),
    FreeLLMNode(
        id="pollinations:deepseek-v4-flash",
        provider="Pollinations",
        model="deepseek/deepseek-v4-flash",
        url="https://gen.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=22,
        context_window=128000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="pollinations:gpt-5.6-luna",
        provider="Pollinations",
        model="openai/gpt-5.6-luna",
        url="https://gen.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=23,
        context_window=128000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="pollinations:gpt-5.6-sol",
        provider="Pollinations",
        model="openai/gpt-5.6-sol",
        url="https://gen.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=24,
        context_window=128000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="pollinations:llama-3.3-70b",
        provider="Pollinations",
        model="meta/llama-3.3-70b-instruct",
        url="https://gen.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=25,
        context_window=128000,
        max_tokens=8192,
    ),
    FreeLLMNode(
        id="pollinations:gpt-oss-20b",
        provider="Pollinations",
        model="openai/gpt-oss-20b",
        url="https://gen.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=26,
        context_window=128000,
        max_tokens=4096,
    ),
)


_PROVIDER_KEY_ALIASES: dict[str, str] = {
    "groq": "GROQ_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "google": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "zai": "ZAI_API_KEY",
    "z.ai": "ZAI_API_KEY",
    "zhipu": "ZAI_API_KEY",
    "cohere": "COHERE_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "nim": "NVIDIA_API_KEY",
    "kilo": "KILO_API_KEY",
    "llm7": "LLM7_API_KEY",
    "pollinations": "POLLINATIONS_API_KEY",
}


class FreeLLMRouter:
    """
    Manages the free LLM API catalog, persistent API keys/preferences,
    cooldown tracking on 429/401/5xx errors, and seamless failover across providers.
    """

    def __init__(self, state_file: Path | None = None) -> None:
        self.state_file = state_file or STATE_FILE
        self.catalog: list[FreeLLMNode] = sorted(DEFAULT_FREE_LLM_CATALOG, key=lambda n: n.priority)
        self._cooldowns: dict[str, tuple[float, str]] = {}
        self._stats: dict[str, dict[str, int]] = {}
        self._preferred_model: str = "auto"
        self._api_keys: dict[str, str] = {}
        self._last_active_node_id: str | None = None
        self._load_state()

    def _load_state(self) -> None:
        try:
            if self.state_file.exists():
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                self._preferred_model = str(raw.get("preferred_model") or "auto").strip() or "auto"
                keys = raw.get("api_keys") or {}
                if isinstance(keys, dict):
                    self._api_keys = {str(k).upper(): str(v).strip() for k, v in keys.items() if str(v).strip()}
        except Exception:
            pass

    def _save_state(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "preferred_model": self._preferred_model,
                "api_keys": self._api_keys,
                "catalog_sources": [
                    "https://github.com/mnfst/awesome-free-llm-apis",
                    "https://github.com/public-apis/public-apis",
                ],
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.state_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _get_api_key(self, env_key: str) -> str:
        if not env_key:
            return ""
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
        with _STATE_LOCK:
            return self._api_keys.get(env_key.upper(), "")

    def set_api_key(self, provider: str, key: str) -> str:
        raw_p = (provider or "").strip().lower()
        clean_k = (key or "").strip()
        env_key = _PROVIDER_KEY_ALIASES.get(raw_p, raw_p.upper() if raw_p.endswith("_API_KEY") else "")
        if not env_key:
            known = ", ".join(sorted({"groq", "gemini", "openrouter", "zai", "cohere", "nvidia", "kilo", "llm7"}))
            raise ValueError(f"Неизвестный провайдер `{provider}`. Доступны: {known}")
        with _STATE_LOCK:
            if clean_k.lower() in ("", "none", "clear", "delete", "-"):
                self._api_keys.pop(env_key, None)
                self._save_state()
                return f"Ключ `{env_key}` удалён."
            self._api_keys[env_key] = clean_k
            # Clear cooldowns for nodes belonging to this key
            for node in self.catalog:
                if node.env_key == env_key:
                    self._cooldowns.pop(node.id, None)
            self._save_state()
        return f"Ключ `{env_key}` сохранён — провайдер `{provider}` активирован с высшим приоритетом!"

    def resolve_node(self, spec: str) -> FreeLLMNode | None:
        s = (spec or "").strip()
        if not s or s.lower() == "auto":
            return None
        if s.isdigit():
            idx = int(s) - 1
            if 0 <= idx < len(self.catalog):
                return self.catalog[idx]
            return None
        s_low = s.lower()
        for node in self.catalog:
            if node.id.lower() == s_low or node.model.lower() == s_low:
                return node
        for node in self.catalog:
            if s_low in node.id.lower() or s_low in node.model.lower() or s_low in node.provider.lower():
                return node
        return None

    def set_preferred_model(self, spec: str) -> str:
        s = (spec or "").strip()
        if not s or s.lower() in ("auto", "default", "авто"):
            with _STATE_LOCK:
                self._preferred_model = "auto"
                self._save_state()
            return "Режим переключен на `auto` (умный выбор лучших бесплатных API и авто-переключение при лимитах)."
        node = self.resolve_node(s)
        if node is None:
            raise ValueError(f"Модель `{spec}` не найдена в пуле. Используйте `/models` для списка.")
        with _STATE_LOCK:
            self._preferred_model = node.id
            self._cooldowns.pop(node.id, None)
            self._save_state()
        return f"Основная модель: `{node.id}` ({node.provider} • `{node.model}`, при лимите — авто-переключение на резерв)."

    def get_preferred_model(self) -> str:
        with _STATE_LOCK:
            return self._preferred_model

    def clear_cooldowns(self) -> None:
        with _STATE_LOCK:
            self._cooldowns.clear()

    def _is_available(self, node: FreeLLMNode) -> tuple[bool, str]:
        if node.auth_mode == "bearer_required" and not self._get_api_key(node.env_key):
            return False, "needs_key"
        now = time.time()
        with _STATE_LOCK:
            until, reason = self._cooldowns.get(node.id, (0.0, ""))
            if until > now:
                return False, f"cooldown:{int(until - now)}s ({reason})"
        return True, "ready"

    def _mark_cooldown(self, node_id: str, seconds: int, reason: str) -> None:
        with _STATE_LOCK:
            self._cooldowns[node_id] = (time.time() + max(5, seconds), reason)
            st = self._stats.setdefault(node_id, {"ok": 0, "fail": 0})
            st["fail"] += 1

    def _mark_success(self, node_id: str) -> None:
        with _STATE_LOCK:
            self._cooldowns.pop(node_id, None)
            st = self._stats.setdefault(node_id, {"ok": 0, "fail": 0})
            st["ok"] += 1
            self._last_active_node_id = node_id

    def get_active_summary(self) -> str:
        with _STATE_LOCK:
            pref = self._preferred_model
            last_id = self._last_active_node_id
        zero_auth_ready = sum(1 for n in self.catalog if n.auth_mode != "bearer_required")
        keyed_ready = sum(1 for n in self.catalog if n.auth_mode == "bearer_required" and self._get_api_key(n.env_key))
        if pref and pref != "auto":
            return f"Free Pool ({pref} -> авто-резерв)"
        if last_id:
            return f"Free Pool Auto ({last_id} • {zero_auth_ready}+{keyed_ready} узлов)"
        return f"Free Pool Auto ({zero_auth_ready}+{keyed_ready} узлов)"

    def list_nodes_status(self) -> list[dict[str, Any]]:
        now = time.time()
        rows: list[dict[str, Any]] = []
        with _STATE_LOCK:
            pref = self._preferred_model
            cooldowns = dict(self._cooldowns)
            stats = {k: dict(v) for k, v in self._stats.items()}
        for idx, node in enumerate(self.catalog, start=1):
            has_key = bool(self._get_api_key(node.env_key)) if node.env_key else False
            until, reason = cooldowns.get(node.id, (0.0, ""))
            if node.auth_mode == "bearer_required" and not has_key:
                status = "needs_key"
                detail = f"Нет ключа {node.env_key}"
            elif until > now:
                status = "cooldown"
                detail = f"Лимит/пауза {int(until - now)}с ({reason})"
            else:
                status = "active"
                detail = "Готов (с ключом)" if has_key else "Готов (без ключа)"
            st = stats.get(node.id, {"ok": 0, "fail": 0})
            rows.append(
                {
                    "num": idx,
                    "id": node.id,
                    "provider": node.provider,
                    "model": node.model,
                    "context_window": node.context_window,
                    "auth_mode": node.auth_mode,
                    "env_key": node.env_key,
                    "status": status,
                    "detail": detail,
                    "selected": (node.id == pref),
                    "ok": st["ok"],
                    "fail": st["fail"],
                }
            )
        return rows

    def _build_candidate_order(self, preferred_model: str | None = None) -> list[FreeLLMNode]:
        spec = (preferred_model or self._preferred_model or "auto").strip()
        pref_node = self.resolve_node(spec) if spec and spec.lower() not in ("auto", "huihui-qwen:latest", "huihui-coder:latest") else None

        ready_nodes: list[FreeLLMNode] = []
        cooldown_nodes: list[FreeLLMNode] = []
        for node in self.catalog:
            if node.auth_mode == "bearer_required" and not self._get_api_key(node.env_key):
                continue
            ok, _ = self._is_available(node)
            if ok:
                ready_nodes.append(node)
            else:
                cooldown_nodes.append(node)

        # Put cooldown nodes at the very end as last-resort fallback if everything else is exhausted
        ordered = ready_nodes + cooldown_nodes
        if pref_node is not None and pref_node in ordered:
            ordered = [pref_node] + [n for n in ordered if n.id != pref_node.id]
        return ordered

    def _build_headers(self, node: FreeLLMNode) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "VortexCode/1.0 (Linux; FreeLLMRouter)",
        }
        api_key = self._get_api_key(node.env_key) if node.env_key else ""
        if node.auth_mode == "none":
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        elif node.auth_mode == "bearer_optional":
            headers["Authorization"] = f"Bearer {api_key or 'anonymous'}"
        elif node.auth_mode == "bearer_required" and api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if node.provider == "OpenRouter":
            headers["HTTP-Referer"] = "https://github.com/vortexcode/harness"
            headers["X-Title"] = "VortexCode Harness"
        return headers

    @staticmethod
    def _extract_from_json_payload(data: dict[str, Any]) -> tuple[str, str, int, int]:
        choices = data.get("choices") or []
        content = ""
        reasoning = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            raw_c = msg.get("content")
            if isinstance(raw_c, list):
                content = "\n".join(str(p.get("text", "")) for p in raw_c if isinstance(p, dict))
            elif raw_c is not None:
                content = str(raw_c)
            reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        usage = data.get("usage") or {}
        prompt_toks = int(usage.get("prompt_tokens") or 0)
        comp_toks = int(usage.get("completion_tokens") or 0)
        return content, reasoning, prompt_toks, comp_toks

    @staticmethod
    def _salvage_reasoning_if_needed(content: str, reasoning: str) -> str:
        clean = (content or "").strip()
        if clean:
            return clean
        r = (reasoning or "").strip()
        if not r:
            return ""
        # Check if an explicit harness command block accidentally landed inside reasoning
        if "DISCUSSION" in r and "```" in r:
            idx = r.rfind("DISCUSSION")
            return r[idx:].strip()
        m_cmd = re.search(
            r"(?ms)(?:^|\n)```[a-zA-Z0-9_-]*\n(?:write_file|edit|open|submit|vuln_scan|flag_scan)[\s\S]+?```",
            r,
        )
        if m_cmd:
            return "DISCUSSION\nВыполняю команду.\n" + m_cmd.group(0).strip()
        return ""

    def _call_single_node(
        self,
        node: FreeLLMNode,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.15,
        max_tokens: int = 4096,
        stream: bool = True,
        stop_event: threading.Event | None = None,
        on_token: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        headers = self._build_headers(node)
        use_stream = bool(stream and node.supports_streaming)
        capped_max_tokens = min(max_tokens, node.max_tokens)
        payload: dict[str, Any] = {
            "model": node.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": capped_max_tokens,
            "stream": use_stream,
        }

        resp = _HTTP_SESSION.post(
            node.url,
            headers=headers,
            json=payload,
            stream=use_stream,
            timeout=(8, 45 if use_stream else 60),
        )
        resp.encoding = "utf-8"

        try:
            if resp.status_code != 200:
                err_body = ""
                try:
                    err_body = resp.text[:260]
                except Exception:
                    pass
                raise RuntimeError(f"HTTP {resp.status_code}: {err_body}")

            ctype = (resp.headers.get("Content-Type") or "").lower()
            if not use_stream or "text/event-stream" not in ctype:
                raw_text = resp.content.decode("utf-8", errors="replace") if resp.content is not None else resp.text
                # Some gateways return SSE lines even without text/event-stream content-type
                if raw_text.lstrip().startswith("data:"):
                    collected_c: list[str] = []
                    collected_r: list[str] = []
                    for ln in raw_text.splitlines():
                        ln = ln.strip()
                        if not ln.startswith("data:"):
                            continue
                        chunk_s = ln[5:].strip()
                        if chunk_s == "[DONE]":
                            break
                        try:
                            obj = json.loads(chunk_s)
                        except Exception:
                            continue
                        ch0 = (obj.get("choices") or [{}])[0]
                        delta = ch0.get("delta") or {}
                        c_tok = delta.get("content") or ""
                        r_tok = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if r_tok:
                            collected_r.append(r_tok)
                            if on_thinking:
                                on_thinking(r_tok)
                        if c_tok:
                            collected_c.append(c_tok)
                            if on_token:
                                on_token(c_tok)
                    final_txt = self._salvage_reasoning_if_needed("".join(collected_c), "".join(collected_r))
                    if not final_txt:
                        raise RuntimeError("Empty content from SSE payload")
                    return {
                        "content": final_txt,
                        "prompt_tokens": 0,
                        "completion_tokens": max(1, len(final_txt) // 4),
                        "done_reason": "stop",
                    }

                data = json.loads(raw_text)
                content, reasoning, p_toks, c_toks = self._extract_from_json_payload(data)
                if reasoning and on_thinking:
                    on_thinking(reasoning)
                final_txt = self._salvage_reasoning_if_needed(content, reasoning)
                if not final_txt:
                    raise RuntimeError("Empty content in JSON response")
                if on_token:
                    on_token(final_txt)
                return {
                    "content": final_txt,
                    "prompt_tokens": p_toks,
                    "completion_tokens": c_toks or max(1, len(final_txt) // 4),
                    "done_reason": "stop",
                }

            # Streaming SSE branch
            collected_c = []
            collected_r = []
            prompt_toks = 0
            comp_toks = 0
            done_reason = "stop"
            for raw_line in resp.iter_lines(decode_unicode=False):
                if stop_event is not None and stop_event.is_set():
                    break
                if not raw_line:
                    continue
                line = (
                    raw_line.decode("utf-8", errors="replace")
                    if isinstance(raw_line, (bytes, bytearray))
                    else str(raw_line)
                ).strip()
                if not line.startswith("data:"):
                    continue
                chunk_s = line[5:].strip()
                if chunk_s == "[DONE]":
                    break
                try:
                    obj = json.loads(chunk_s)
                except Exception:
                    continue
                usage = obj.get("usage")
                if isinstance(usage, dict):
                    prompt_toks = int(usage.get("prompt_tokens") or prompt_toks)
                    comp_toks = int(usage.get("completion_tokens") or comp_toks)
                choices = obj.get("choices") or []
                if not choices:
                    continue
                ch0 = choices[0]
                if ch0.get("finish_reason"):
                    done_reason = str(ch0["finish_reason"]).lower()
                delta = ch0.get("delta") or {}
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    r_tok = str(delta.get("reasoning_content") or delta.get("reasoning") or "")
                    collected_r.append(r_tok)
                    if on_thinking:
                        on_thinking(r_tok)
                if delta.get("content"):
                    c_tok = str(delta["content"])
                    collected_c.append(c_tok)
                    if on_token:
                        on_token(c_tok)

            if stop_event is not None and stop_event.is_set():
                return {
                    "content": "".join(collected_c),
                    "prompt_tokens": prompt_toks,
                    "completion_tokens": comp_toks or max(1, len("".join(collected_c)) // 4),
                    "done_reason": "user_stop",
                }

            final_txt = self._salvage_reasoning_if_needed("".join(collected_c), "".join(collected_r))
            if not final_txt:
                raise RuntimeError("Empty content from streaming response")
            return {
                "content": final_txt,
                "prompt_tokens": prompt_toks,
                "completion_tokens": comp_toks or max(1, len(final_txt) // 4),
                "done_reason": done_reason,
            }
        finally:
            try:
                resp.close()
            except Exception:
                pass

    @staticmethod
    def _classify_error_cooldown(exc: Exception) -> tuple[int, str]:
        msg = str(exc)
        m_code = re.search(r"HTTP (\d{3}):", msg)
        code = int(m_code.group(1)) if m_code else 0
        if code == 429 or "rate limit" in msg.lower() or "quota" in msg.lower() or "too many requests" in msg.lower():
            return 75, "HTTP 429 Лимит"
        if code in (401, 402, 403):
            return 600, f"HTTP {code} Доступ/Квота"
        if code == 404:
            return 600, "HTTP 404 Модель не найдена"
        if code >= 500 or "timeout" in msg.lower() or "timed out" in msg.lower():
            return 45, f"HTTP {code}" if code else "Таймаут/Сеть"
        return 45, msg[:60]

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.15,
        max_tokens: int = 4096,
        preferred_model: str | None = None,
        stream: bool = True,
        stop_event: threading.Event | None = None,
        on_token: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """
        Execute an OpenAI-compatible chat completion across the free LLM pool,
        failing over seamlessly to the next healthy node on 429/timeout/errors.
        """
        candidates = self._build_candidate_order(preferred_model=preferred_model)
        if not candidates:
            raise RuntimeError("Нет доступных бесплатных LLM-узлов в каталоге.")

        errors: list[str] = []
        total = len(candidates)
        for idx, node in enumerate(candidates):
            if stop_event is not None and stop_event.is_set():
                raise KeyboardInterrupt()
            try:
                res = self._call_single_node(
                    node,
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=stream,
                    stop_event=stop_event,
                    on_token=on_token,
                    on_thinking=on_thinking,
                )
                self._mark_success(node.id)
                return {
                    **res,
                    "node": node,
                    "node_id": node.id,
                    "provider": node.provider,
                    "model": node.model,
                }
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                cd_sec, cd_reason = self._classify_error_cooldown(exc)
                self._mark_cooldown(node.id, cd_sec, cd_reason)
                errors.append(f"{node.id}: {cd_reason}")
                if idx + 1 < total:
                    nxt = candidates[idx + 1]
                    notice = (
                        f"⚡ [Лимит/сбой API ({cd_reason}) на {node.provider}/{node.model} "
                        f"-> мгновенное переключение на {nxt.provider}/{nxt.model}]"
                    )
                    if on_status:
                        on_status(notice)
                continue

        raise RuntimeError("Все бесплатные LLM API временно исчерпали лимиты: " + " | ".join(errors[:6]))


_DEFAULT_ROUTER: FreeLLMRouter | None = None
_ROUTER_SINGLETON_LOCK = threading.Lock()


def get_free_router() -> FreeLLMRouter:
    global _DEFAULT_ROUTER
    with _ROUTER_SINGLETON_LOCK:
        if _DEFAULT_ROUTER is None:
            _DEFAULT_ROUTER = FreeLLMRouter()
        return _DEFAULT_ROUTER
