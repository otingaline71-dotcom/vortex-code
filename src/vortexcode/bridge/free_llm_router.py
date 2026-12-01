"""
Multi-Provider Free LLM API Router & Automatic Failover Pool for VortexCode.

Enhanced with OmniRoute & freellmapi patterns:
- Multi-tier routing (Tier 2 Keyed Free APIs -> Tier 3 Zero-Auth Public APIs)
- Multi-key rotation per provider on 429/401/403
- Circuit Breaker (closed / open / half_open) + exponential backoff + health score
- Routing strategies: `priority`, `latency_weighted`, `least_used`, `round_robin`
- At-rest key obfuscation (`enc:v1:...`) + safe masking for UI/logs
- Dynamic catalog refresh & Markdown provider-table parser (`awesome-free-llm-apis` / `/v1/models`)
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests

from vortexcode import REPO_ROOT

STATE_FILE = REPO_ROOT / ".vortex_memory" / "free_llm_state.json"
CATALOG_CACHE_FILE = REPO_ROOT / ".vortex_memory" / "free_llm_catalog_cache.json"

VALID_STRATEGIES = ("priority", "latency_weighted", "least_used", "round_robin")

# Fast-failover tuning: never let one dead provider stall the whole agent.
_CONNECT_TIMEOUT = 5.0
_STREAM_READ_TIMEOUT = 12.0
_JSON_READ_TIMEOUT = 20.0
_TOTAL_BUDGET_SECONDS = 75.0
_MAX_ATTEMPTS_PER_PROVIDER = 2

_STATE_LOCK = threading.Lock()
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.headers.update(
    {
        "Content-Type": "application/json",
        "User-Agent": "VortexCode/1.1 (Linux; FreeLLMRouter)",
    }
)


def _derive_obfuscation_key() -> bytes:
    seed = os.environ.get("VORTEX_SECRET_KEY") or f"vortexcode::{os.environ.get('USER', 'local')}::router-v1"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def _encode_secret(plain: str) -> str:
    raw = (plain or "").strip()
    if not raw or raw.startswith("enc:v1:"):
        return raw
    key = _derive_obfuscation_key()
    data = raw.encode("utf-8")
    xored = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
    token = base64.urlsafe_b64encode(xored).decode("ascii")
    return f"enc:v1:{token}"


def _decode_secret(stored: str) -> str:
    raw = (stored or "").strip()
    if not raw:
        return ""
    if not raw.startswith("enc:v1:"):
        return raw
    token = raw[len("enc:v1:") :]
    try:
        xored = base64.urlsafe_b64decode(token.encode("ascii"))
        key = _derive_obfuscation_key()
        plain = bytes(b ^ key[i % len(key)] for i, b in enumerate(xored))
        return plain.decode("utf-8")
    except Exception:
        return ""


def mask_api_key(key: str) -> str:
    s = (key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}...{s[-4:]}"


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
    tier: int = 3  # 1=Colab/local, 2=Keyed free tier, 3=Zero-auth public pool
    source: str = "builtin"


# Ordered by coding capability, reliability, and speed
DEFAULT_FREE_LLM_CATALOG: tuple[FreeLLMNode, ...] = (
    # --- Tier 2: Optional Keyed Free-Tier Providers (promoted when API key is configured) ---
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
        tier=2,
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
        tier=2,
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
        tier=2,
    ),
    FreeLLMNode(
        id="cerebras:llama-3.3-70b",
        provider="Cerebras",
        model="llama-3.3-70b",
        url="https://api.cerebras.ai/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="CEREBRAS_API_KEY",
        priority=3,
        context_window=131072,
        max_tokens=8192,
        tier=2,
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
        tier=2,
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
        tier=2,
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
        tier=2,
    ),
    FreeLLMNode(
        id="github:gpt-4o-mini",
        provider="GitHub Models",
        model="gpt-4o-mini",
        url="https://models.inference.ai.azure.com/chat/completions",
        auth_mode="bearer_required",
        env_key="GITHUB_TOKEN",
        priority=6,
        context_window=128000,
        max_tokens=8192,
        tier=2,
    ),
    FreeLLMNode(
        id="mistral:codestral-latest",
        provider="Mistral",
        model="codestral-latest",
        url="https://api.mistral.ai/v1/chat/completions",
        auth_mode="bearer_required",
        env_key="MISTRAL_API_KEY",
        priority=7,
        context_window=256000,
        max_tokens=8192,
        tier=2,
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
        tier=2,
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
        tier=2,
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
        tier=2,
    ),
    # --- Tier 3: Zero-Auth Public LLM Pool (active immediately without any API key) ---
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
    ),
    FreeLLMNode(
        id="pollinations:openai-fast",
        provider="Pollinations",
        model="openai-fast",
        url="https://text.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=8,
        context_window=128000,
        max_tokens=4096,
        tier=3,
    ),
    FreeLLMNode(
        id="pollinations:gpt-5.4-nano",
        provider="Pollinations",
        model="openai/gpt-5.4-nano",
        url="https://gen.pollinations.ai/v1/chat/completions",
        auth_mode="none",
        env_key="POLLINATIONS_API_KEY",
        priority=9,
        context_window=400000,
        max_tokens=8192,
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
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
        tier=3,
    ),
)


_PROVIDER_KEY_ALIASES: dict[str, str] = {
    "groq": "GROQ_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "google": "GEMINI_API_KEY",
    "cerebras": "CEREBRAS_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "github": "GITHUB_TOKEN",
    "gh": "GITHUB_TOKEN",
    "mistral": "MISTRAL_API_KEY",
    "cloudflare": "CLOUDFLARE_API_KEY",
    "cf": "CLOUDFLARE_API_KEY",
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


def parse_markdown_provider_table(md_text: str) -> list[FreeLLMNode]:
    """
    Parse Markdown provider/model tables (e.g. from `awesome-free-llm-apis`) into `FreeLLMNode` entries.
    Supports tables with columns like: Provider | Model | Endpoint / URL | Auth / Key.
    """
    nodes: list[FreeLLMNode] = []
    seen_ids: set[str] = set()
    url_re = re.compile(r"https://[^\s|`\)\]>]+")

    for raw_line in (md_text or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or line.count("|") < 3:
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if not cells or all(re.match(r"^[:\-\s]+$", c) for c in cells):
            continue
        if cells[0].lower() in ("provider", "провайдер", "name", "service"):
            continue

        provider = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cells[0]).strip(" `*")
        if not provider:
            continue

        # Locate URL across any cell
        url = ""
        for cell in cells:
            m = url_re.search(cell)
            if m:
                url = m.group(0).rstrip(".,;)")
                break
        if not url:
            continue
        if not url.endswith("/chat/completions") and "/v1" in url and not url.endswith("/v1"):
            pass
        elif url.rstrip("/").endswith("/v1"):
            url = url.rstrip("/") + "/chat/completions"

        model_raw = cells[1] if len(cells) > 1 else "auto"
        model = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", model_raw).strip(" `*") or "auto"
        auth_cell = " ".join(cells[2:]).lower()
        if "none" in auth_cell or "no key" in auth_cell or "free" in auth_cell and "key" not in auth_cell:
            auth_mode = "none"
            env_key = ""
            tier = 3
        else:
            auth_mode = "bearer_required"
            prov_slug = re.sub(r"[^a-z0-9]+", "_", provider.lower()).strip("_")
            env_key = _PROVIDER_KEY_ALIASES.get(prov_slug, f"{prov_slug.upper()}_API_KEY")
            tier = 2

        nid = f"{re.sub(r'[^a-z0-9]+', '-', provider.lower()).strip('-')}:{re.sub(r'[^a-z0-9._-]+', '-', model.lower()).strip('-')}"
        if nid in seen_ids:
            continue
        seen_ids.add(nid)
        nodes.append(
            FreeLLMNode(
                id=nid[:64],
                provider=provider[:40],
                model=model[:80],
                url=url,
                auth_mode=auth_mode,
                env_key=env_key,
                priority=40 + len(nodes),
                tier=tier,
                source="markdown_catalog",
            )
        )
    return nodes


class FreeLLMRouter:
    """
    Manages the free LLM API catalog, multi-key rotation, circuit breakers,
    routing strategies, dynamic catalog discovery, and seamless failover across providers.
    """

    def __init__(
        self,
        state_file: Path | None = None,
        catalog_cache_file: Path | None = None,
        circuit_breaker_threshold: int = 3,
    ) -> None:
        self.state_file = state_file or STATE_FILE
        self.catalog_cache_file = catalog_cache_file or (self.state_file.parent / "free_llm_catalog_cache.json")
        self.circuit_breaker_threshold = max(1, int(circuit_breaker_threshold))
        self.catalog: list[FreeLLMNode] = sorted(DEFAULT_FREE_LLM_CATALOG, key=lambda n: n.priority)
        self._cooldowns: dict[str, tuple[float, str]] = {}
        self._stats: dict[str, dict[str, Any]] = {}
        self._circuit: dict[str, dict[str, Any]] = {}
        self._preferred_model: str = "auto"
        self._strategy: str = "priority"
        self._api_keys: dict[str, str] = {}
        self._api_key_pools: dict[str, list[str]] = {}
        self._key_cursor: dict[str, int] = {}
        self._rr_cursor: int = 0
        self._last_active_node_id: str | None = None
        self._last_catalog_refresh: float = 0.0
        self._failover_log: list[dict[str, Any]] = []
        self._load_state()
        self._load_cached_catalog()

    def _load_state(self) -> None:
        try:
            if self.state_file.exists():
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                self._preferred_model = str(raw.get("preferred_model") or "auto").strip() or "auto"
                strat = str(raw.get("strategy") or "priority").strip().lower()
                self._strategy = strat if strat in VALID_STRATEGIES else "priority"
                keys = raw.get("api_keys") or {}
                if isinstance(keys, dict):
                    for k, v in keys.items():
                        ek = str(k).upper()
                        decoded = _decode_secret(str(v))
                        if decoded:
                            self._api_keys[ek] = decoded
                            self._api_key_pools.setdefault(ek, [])
                            if decoded not in self._api_key_pools[ek]:
                                self._api_key_pools[ek].append(decoded)
                pools = raw.get("api_key_pools") or {}
                if isinstance(pools, dict):
                    for k, lst in pools.items():
                        ek = str(k).upper()
                        if not isinstance(lst, list):
                            continue
                        cleaned = [d for d in (_decode_secret(str(x)) for x in lst) if d]
                        if cleaned:
                            self._api_key_pools[ek] = list(dict.fromkeys(cleaned))
                            self._api_keys.setdefault(ek, cleaned[0])
        except Exception:
            pass

    def _save_state(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            encoded_keys = {k: _encode_secret(v) for k, v in self._api_keys.items() if v}
            encoded_pools = {
                k: [_encode_secret(x) for x in lst if x]
                for k, lst in self._api_key_pools.items()
                if lst
            }
            payload = {
                "preferred_model": self._preferred_model,
                "strategy": self._strategy,
                "api_keys": encoded_keys,
                "api_key_pools": encoded_pools,
                "catalog_sources": [
                    "https://github.com/mnfst/awesome-free-llm-apis",
                    "https://github.com/public-apis/public-apis",
                    "https://github.com/tashfeenahmed/freellmapi",
                    "https://github.com/diegosouzapw/OmniRoute",
                ],
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.state_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _load_cached_catalog(self) -> None:
        try:
            if not self.catalog_cache_file.exists():
                return
            raw = json.loads(self.catalog_cache_file.read_text(encoding="utf-8"))
            self._last_catalog_refresh = float(raw.get("refreshed_at") or 0.0)
            extra_nodes: list[FreeLLMNode] = []
            for item in raw.get("nodes") or []:
                if isinstance(item, dict) and item.get("id") and item.get("url") and item.get("model"):
                    extra_nodes.append(
                        FreeLLMNode(
                            id=str(item["id"]),
                            provider=str(item.get("provider") or "Dynamic"),
                            model=str(item["model"]),
                            url=str(item["url"]),
                            auth_mode=str(item.get("auth_mode") or "none"),
                            env_key=str(item.get("env_key") or ""),
                            priority=int(item.get("priority") or 30),
                            context_window=int(item.get("context_window") or 128000),
                            max_tokens=int(item.get("max_tokens") or 8192),
                            supports_streaming=bool(item.get("supports_streaming", True)),
                            cooldown_seconds=int(item.get("cooldown_seconds") or 75),
                            tier=int(item.get("tier") or 3),
                            source=str(item.get("source") or "discovered"),
                        )
                    )
            self._merge_catalog_nodes(extra_nodes)
        except Exception:
            pass

    def _merge_catalog_nodes(self, extra_nodes: list[FreeLLMNode]) -> int:
        if not extra_nodes:
            return 0
        existing_ids = {n.id for n in self.catalog}
        added = 0
        for node in extra_nodes:
            if node.id not in existing_ids:
                self.catalog.append(node)
                existing_ids.add(node.id)
                added += 1
        self.catalog.sort(key=lambda n: (n.priority, n.id))
        return added

    def _get_api_keys(self, env_key: str) -> list[str]:
        if not env_key:
            return []
        keys: list[str] = []
        env_raw = os.environ.get(env_key, "").strip()
        if env_raw:
            for part in env_raw.split(","):
                p = part.strip()
                if p and p not in keys:
                    keys.append(p)
        with _STATE_LOCK:
            for k in self._api_key_pools.get(env_key.upper(), []):
                if k and k not in keys:
                    keys.append(k)
            single = self._api_keys.get(env_key.upper(), "")
            if single and single not in keys:
                keys.append(single)
        return keys

    def _get_api_key(self, env_key: str) -> str:
        keys = self._get_api_keys(env_key)
        if not keys:
            return ""
        with _STATE_LOCK:
            idx = self._key_cursor.get(env_key.upper(), 0) % len(keys)
        return keys[idx]

    def _rotate_api_key(self, env_key: str) -> bool:
        keys = self._get_api_keys(env_key)
        if len(keys) <= 1:
            return False
        with _STATE_LOCK:
            cur = self._key_cursor.get(env_key.upper(), 0)
            self._key_cursor[env_key.upper()] = (cur + 1) % len(keys)
        return True

    def set_api_key(self, provider: str, key: str) -> str:
        raw_p = (provider or "").strip().lower()
        clean_k = (key or "").strip()
        env_key = _PROVIDER_KEY_ALIASES.get(raw_p, raw_p.upper() if raw_p.endswith("_API_KEY") else "")
        if not env_key:
            known = ", ".join(sorted({"groq", "gemini", "cerebras", "openrouter", "github", "mistral", "zai", "cohere", "nvidia", "kilo", "llm7"}))
            raise ValueError(f"Неизвестный провайдер `{provider}`. Доступны: {known}")
        with _STATE_LOCK:
            if clean_k.lower() in ("", "none", "clear", "delete", "-"):
                self._api_keys.pop(env_key, None)
                self._api_key_pools.pop(env_key, None)
                self._key_cursor.pop(env_key, None)
                self._save_state()
                return f"Ключ `{env_key}` удалён."
            parts = [p.strip() for p in clean_k.split(",") if p.strip()]
            self._api_key_pools[env_key] = list(dict.fromkeys(parts))
            self._api_keys[env_key] = parts[0]
            self._key_cursor[env_key] = 0
            for node in self.catalog:
                if node.env_key == env_key:
                    self._cooldowns.pop(node.id, None)
                    self._circuit.pop(node.id, None)
            self._save_state()
        return f"Ключ `{env_key}` сохранён ({len(parts)} шт.) — провайдер `{provider}` активирован с высшим приоритетом!"

    def add_api_key(self, provider: str, key: str) -> str:
        """Append an additional API key to a provider's rotation pool."""
        raw_p = (provider or "").strip().lower()
        clean_k = (key or "").strip()
        env_key = _PROVIDER_KEY_ALIASES.get(raw_p, raw_p.upper() if raw_p.endswith("_API_KEY") else "")
        if not env_key:
            raise ValueError(f"Неизвестный провайдер `{provider}`.")
        if not clean_k:
            raise ValueError("Пустой ключ.")
        with _STATE_LOCK:
            pool = self._api_key_pools.setdefault(env_key, [])
            if clean_k not in pool:
                pool.append(clean_k)
            self._api_keys.setdefault(env_key, clean_k)
            for node in self.catalog:
                if node.env_key == env_key:
                    self._cooldowns.pop(node.id, None)
                    self._circuit.pop(node.id, None)
            self._save_state()
            cnt = len(pool)
        return f"Добавлен ключ #{cnt} для `{env_key}` ({mask_api_key(clean_k)})."

    def set_strategy(self, strategy: str) -> str:
        strat = (strategy or "").strip().lower()
        if strat not in VALID_STRATEGIES:
            raise ValueError(f"Неизвестная стратегия `{strategy}`. Доступно: {', '.join(VALID_STRATEGIES)}")
        with _STATE_LOCK:
            self._strategy = strat
            self._save_state()
        return f"Стратегия роутинга: `{strat}`"

    def get_strategy(self) -> str:
        with _STATE_LOCK:
            return self._strategy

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
            self._circuit.pop(node.id, None)
            self._save_state()
        return f"Основная модель: `{node.id}` ({node.provider} • `{node.model}`, при лимите — авто-переключение на резерв)."

    def get_preferred_model(self) -> str:
        with _STATE_LOCK:
            return self._preferred_model

    def clear_cooldowns(self) -> None:
        with _STATE_LOCK:
            self._cooldowns.clear()
            self._circuit.clear()

    def _get_circuit_state(self, node_id: str, now: float | None = None) -> str:
        cur_t = now if now is not None else time.time()
        c = self._circuit.get(node_id)
        if not c:
            return "closed"
        state = str(c.get("state") or "closed")
        if state == "open" and cur_t >= float(c.get("open_until") or 0.0):
            return "half_open"
        return state

    def _is_available(self, node: FreeLLMNode) -> tuple[bool, str]:
        if node.auth_mode == "bearer_required" and not self._get_api_key(node.env_key):
            return False, "needs_key"
        now = time.time()
        with _STATE_LOCK:
            c_state = self._get_circuit_state(node.id, now)
            until, reason = self._cooldowns.get(node.id, (0.0, ""))
            if c_state == "open" and until > now:
                return False, f"circuit_open:{int(until - now)}s ({reason})"
            if until > now and c_state != "half_open":
                return False, f"cooldown:{int(until - now)}s ({reason})"
            if c_state == "half_open":
                return True, "half_open"
        return True, "ready"

    def _mark_cooldown(self, node_id: str, seconds: int, reason: str) -> None:
        now = time.time()
        with _STATE_LOCK:
            st = self._stats.setdefault(node_id, {"ok": 0, "fail": 0, "avg_latency_ms": 0.0})
            st["fail"] += 1
            c = self._circuit.setdefault(
                node_id,
                {"state": "closed", "failure_streak": 0, "open_until": 0.0, "last_error": ""},
            )
            c["failure_streak"] = int(c.get("failure_streak") or 0) + 1
            c["last_error"] = reason
            streak = c["failure_streak"]
            backoff = min(600, max(5, seconds) * (2 ** min(streak - 1, 3)))
            until = now + backoff
            self._cooldowns[node_id] = (until, reason)
            if streak >= self.circuit_breaker_threshold:
                c["state"] = "open"
                c["open_until"] = until
            else:
                c["state"] = "closed"

    def _mark_success(self, node_id: str, latency_ms: float = 0.0) -> None:
        with _STATE_LOCK:
            self._cooldowns.pop(node_id, None)
            self._circuit[node_id] = {
                "state": "closed",
                "failure_streak": 0,
                "open_until": 0.0,
                "last_error": "",
            }
            st = self._stats.setdefault(node_id, {"ok": 0, "fail": 0, "avg_latency_ms": 0.0})
            st["ok"] += 1
            if latency_ms > 0:
                prev = float(st.get("avg_latency_ms") or 0.0)
                st["avg_latency_ms"] = round((0.35 * latency_ms + 0.65 * prev) if prev > 0 else latency_ms, 1)
            self._last_active_node_id = node_id

    def _record_failover(self, from_id: str, to_id: str, reason: str) -> None:
        with _STATE_LOCK:
            self._failover_log.append(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "from": from_id,
                    "to": to_id,
                    "reason": reason,
                }
            )
            self._failover_log = self._failover_log[-50:]

    def get_active_summary(self) -> str:
        with _STATE_LOCK:
            pref = self._preferred_model
            last_id = self._last_active_node_id
            strat = self._strategy
        zero_auth_ready = sum(1 for n in self.catalog if n.auth_mode != "bearer_required")
        keyed_ready = sum(1 for n in self.catalog if n.auth_mode == "bearer_required" and self._get_api_key(n.env_key))
        if pref and pref != "auto":
            return f"Free Pool ({pref} | {strat})"
        if last_id:
            return f"Free Pool Auto ({last_id} • {strat} • {zero_auth_ready}+{keyed_ready})"
        return f"Free Pool Auto ({strat} • {zero_auth_ready}+{keyed_ready} узлов)"

    @staticmethod
    def _compute_health_score(ok: int, fail: int, circuit_state: str, latency_ms: float) -> int:
        if circuit_state == "open":
            return 10
        base = 90 if circuit_state == "closed" else 60
        total = ok + fail
        if total > 0:
            err_rate = fail / total
            base -= int(err_rate * 45)
            base += min(8, ok)
        if latency_ms > 5000:
            base -= 10
        elif 0 < latency_ms < 1200:
            base += 5
        return max(0, min(100, base))

    def list_nodes_status(self) -> list[dict[str, Any]]:
        now = time.time()
        rows: list[dict[str, Any]] = []
        with _STATE_LOCK:
            pref = self._preferred_model
            cooldowns = dict(self._cooldowns)
            stats = {k: dict(v) for k, v in self._stats.items()}
            circuits = {k: dict(v) for k, v in self._circuit.items()}
        for idx, node in enumerate(self.catalog, start=1):
            keys = self._get_api_keys(node.env_key) if node.env_key else []
            has_key = bool(keys)
            until, reason = cooldowns.get(node.id, (0.0, ""))
            c_info = circuits.get(node.id, {})
            c_state = str(c_info.get("state") or "closed")
            if c_state == "open" and now >= float(c_info.get("open_until") or 0.0):
                c_state = "half_open"

            if node.auth_mode == "bearer_required" and not has_key:
                status = "needs_key"
                detail = f"Нет ключа {node.env_key}"
            elif until > now:
                status = "cooldown"
                detail = f"Лимит/пауза {int(until - now)}с ({reason})"
            elif c_state == "half_open":
                status = "half_open"
                detail = "Пробный (half-open)"
            else:
                status = "active"
                detail = f"Готов ({len(keys)} ключ.)" if has_key else "Готов (без ключа)"

            st = stats.get(node.id, {"ok": 0, "fail": 0, "avg_latency_ms": 0.0})
            ok_cnt = int(st.get("ok") or 0)
            fail_cnt = int(st.get("fail") or 0)
            avg_lat = float(st.get("avg_latency_ms") or 0.0)
            health = 0 if status == "needs_key" else self._compute_health_score(ok_cnt, fail_cnt, c_state, avg_lat)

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
                    "ok": ok_cnt,
                    "fail": fail_cnt,
                    "tier": node.tier,
                    "circuit_state": c_state,
                    "health_score": health,
                    "avg_latency_ms": avg_lat,
                    "last_error": str(c_info.get("last_error") or ""),
                    "keys_count": len(keys),
                    "source": node.source,
                }
            )
        return rows

    def get_diagnostics(self) -> dict[str, Any]:
        with _STATE_LOCK:
            strategy = self._strategy
            pref = self._preferred_model
            last_id = self._last_active_node_id
            failovers = list(self._failover_log)
            refreshed = self._last_catalog_refresh
        nodes = self.list_nodes_status()
        active_cnt = sum(1 for n in nodes if n["status"] in ("active", "half_open"))
        cooldown_cnt = sum(1 for n in nodes if n["status"] == "cooldown")
        needs_key_cnt = sum(1 for n in nodes if n["status"] == "needs_key")
        return {
            "strategy": strategy,
            "preferred_model": pref,
            "last_active_node_id": last_id,
            "total_nodes": len(nodes),
            "active_nodes": active_cnt,
            "cooldown_nodes": cooldown_cnt,
            "needs_key_nodes": needs_key_cnt,
            "last_catalog_refresh": refreshed,
            "failover_log": failovers[-15:],
            "nodes": nodes,
        }

    def refresh_catalog(self, force: bool = False, timeout: float = 5.0) -> dict[str, Any]:
        """
        Discover additional free models from public `/models` endpoints (OpenRouter, Kilo, LLM7, OVH, Pollinations)
        and cache them locally. Fails gracefully when offline.
        """
        now = time.time()
        if not force and self._last_catalog_refresh and (now - self._last_catalog_refresh) < 1800:
            return {"refreshed": False, "cached": True, "added": 0, "total_nodes": len(self.catalog)}

        probes = [
            ("OpenRouter", "https://openrouter.ai/api/v1/models", "https://openrouter.ai/api/v1/chat/completions", "bearer_required", "OPENROUTER_API_KEY", 2, True),
            ("Kilo Code", "https://api.kilo.ai/api/gateway/models", "https://api.kilo.ai/api/gateway/chat/completions", "bearer_optional", "KILO_API_KEY", 3, True),
            ("LLM7.io", "https://api.llm7.io/v1/models", "https://api.llm7.io/v1/chat/completions", "bearer_optional", "LLM7_API_KEY", 3, True),
            ("OVHcloud", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/models", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions", "none", "", 3, False),
        ]
        discovered: list[FreeLLMNode] = []
        sources_ok: list[str] = []

        for prov, models_url, chat_url, auth_mode, env_key, tier, stream_ok in probes:
            try:
                r = _HTTP_SESSION.get(models_url, timeout=timeout)
                if r.status_code != 200:
                    continue
                payload = r.json()
                items = payload.get("data") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
                if not isinstance(items, list):
                    continue
                sources_ok.append(prov)
                count_for_prov = 0
                for item in items:
                    if count_for_prov >= 8:
                        break
                    mid = str(item.get("id") or item.get("name") or "").strip() if isinstance(item, dict) else str(item).strip()
                    if not mid:
                        continue
                    if prov in ("OpenRouter", "Kilo Code") and ":free" not in mid and "/free" not in mid:
                        continue
                    nid = f"{re.sub(r'[^a-z0-9]+', '-', prov.lower()).strip('-')}:{re.sub(r'[^a-z0-9._-]+', '-', mid.lower()).strip('-')}"
                    ctx = int((item.get("context_length") or 128000)) if isinstance(item, dict) else 128000
                    discovered.append(
                        FreeLLMNode(
                            id=nid[:64],
                            provider=prov,
                            model=mid,
                            url=chat_url,
                            auth_mode=auth_mode,
                            env_key=env_key,
                            priority=30 + len(discovered),
                            context_window=max(8192, ctx),
                            max_tokens=8192,
                            supports_streaming=stream_ok,
                            tier=tier,
                            source="discovered",
                        )
                    )
                    count_for_prov += 1
            except Exception:
                continue

        added = self._merge_catalog_nodes(discovered)
        self._last_catalog_refresh = now
        try:
            self.catalog_cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_nodes = [
                {
                    "id": n.id,
                    "provider": n.provider,
                    "model": n.model,
                    "url": n.url,
                    "auth_mode": n.auth_mode,
                    "env_key": n.env_key,
                    "priority": n.priority,
                    "context_window": n.context_window,
                    "max_tokens": n.max_tokens,
                    "supports_streaming": n.supports_streaming,
                    "cooldown_seconds": n.cooldown_seconds,
                    "tier": n.tier,
                    "source": n.source,
                }
                for n in self.catalog
                if n.source != "builtin"
            ]
            self.catalog_cache_file.write_text(
                json.dumps({"refreshed_at": now, "sources_ok": sources_ok, "nodes": cache_nodes}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
        return {
            "refreshed": True,
            "sources_ok": sources_ok,
            "added": added,
            "total_nodes": len(self.catalog),
        }

    def _build_candidate_order(self, preferred_model: str | None = None) -> list[FreeLLMNode]:
        spec = (preferred_model or self._preferred_model or "auto").strip()
        pref_node = (
            self.resolve_node(spec)
            if spec and spec.lower() not in ("auto", "huihui-qwen:latest", "huihui-coder:latest")
            else None
        )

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

        with _STATE_LOCK:
            strat = self._strategy
            stats_snap = {k: dict(v) for k, v in self._stats.items()}
            rr_idx = self._rr_cursor

        if strat == "latency_weighted":
            def _lat_key(n: FreeLLMNode) -> tuple[float, int]:
                st = stats_snap.get(n.id, {})
                lat = float(st.get("avg_latency_ms") or 0.0)
                if lat <= 0:
                    lat = 900.0 + n.priority * 40.0
                return (lat, n.priority)
            ready_nodes.sort(key=_lat_key)
        elif strat == "least_used":
            def _used_key(n: FreeLLMNode) -> tuple[int, int]:
                st = stats_snap.get(n.id, {})
                total = int(st.get("ok") or 0) + int(st.get("fail") or 0)
                return (total, n.priority)
            ready_nodes.sort(key=_used_key)
        elif strat == "round_robin" and ready_nodes:
            shift = rr_idx % len(ready_nodes)
            ready_nodes = ready_nodes[shift:] + ready_nodes[:shift]
            with _STATE_LOCK:
                self._rr_cursor += 1
        else:
            ready_nodes.sort(key=lambda n: (n.tier, n.priority))

        # Sticky last successful node: next messages start on a node that just worked.
        if pref_node is None and self._last_active_node_id:
            for i, node in enumerate(ready_nodes):
                if node.id == self._last_active_node_id:
                    ready_nodes = [ready_nodes[i]] + ready_nodes[:i] + ready_nodes[i + 1 :]
                    break

        # Put cooldown nodes at the very end as last-resort fallback if everything else is exhausted
        ordered = ready_nodes + cooldown_nodes
        if pref_node is not None and pref_node in ordered:
            ordered = [pref_node] + [n for n in ordered if n.id != pref_node.id]
        return ordered

    def _build_headers(self, node: FreeLLMNode) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "VortexCode/1.1 (Linux; FreeLLMRouter)",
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
            timeout=(_CONNECT_TIMEOUT, _STREAM_READ_TIMEOUT if use_stream else _JSON_READ_TIMEOUT),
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
        rotating multi-key pools first and failing over seamlessly to the next healthy node on 429/5xx/errors.
        """
        candidates = self._build_candidate_order(preferred_model=preferred_model)
        if not candidates:
            raise RuntimeError("Нет доступных бесплатных LLM-узлов в каталоге.")

        errors: list[str] = []
        deadline = time.monotonic() + _TOTAL_BUDGET_SECONDS
        failed_providers: set[str] = set()
        provider_attempts: dict[str, int] = {}
        for idx, node in enumerate(candidates):
            if stop_event is not None and stop_event.is_set():
                raise KeyboardInterrupt()
            if time.monotonic() >= deadline:
                errors.append("общий таймаут пула")
                break
            if node.provider in failed_providers:
                continue
            if provider_attempts.get(node.provider, 0) >= _MAX_ATTEMPTS_PER_PROVIDER:
                failed_providers.add(node.provider)
                continue
            provider_attempts[node.provider] = provider_attempts.get(node.provider, 0) + 1

            key_attempts = max(1, len(self._get_api_keys(node.env_key))) if node.env_key else 1
            last_exc: Exception | None = None

            for k_try in range(key_attempts):
                t0 = time.perf_counter()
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
                    lat_ms = (time.perf_counter() - t0) * 1000.0
                    self._mark_success(node.id, latency_ms=lat_ms)
                    return {
                        **res,
                        "node": node,
                        "node_id": node.id,
                        "provider": node.provider,
                        "model": node.model,
                        "latency_ms": round(lat_ms, 1),
                    }
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    last_exc = exc
                    cd_sec, cd_reason = self._classify_error_cooldown(exc)
                    # Rotate key within provider pool before failing over to another provider
                    if k_try + 1 < key_attempts and ("429" in cd_reason or "401" in cd_reason or "403" in cd_reason):
                        if self._rotate_api_key(node.env_key):
                            if on_status:
                                on_status(f"🔑 [Ротация ключа для {node.provider} ({cd_reason})...]")
                            continue
                    break

            assert last_exc is not None
            cd_sec, cd_reason = self._classify_error_cooldown(last_exc)
            self._mark_cooldown(node.id, cd_sec, cd_reason)
            errors.append(f"{node.id}: {cd_reason}")
            # A network/timeout/rate-limit failure is provider-wide: skip its sibling models
            # so one dead provider (e.g. several Kilo Code nodes) cannot stall the request.
            if "HTTP 404" not in cd_reason and "Модель не найдена" not in cd_reason:
                failed_providers.add(node.provider)

            nxt = next((n for n in candidates[idx + 1 :] if n.provider not in failed_providers), None)
            if nxt is not None:
                self._record_failover(node.id, nxt.id, cd_reason)
                notice = (
                    f"⚡ [Сбой API ({cd_reason}) на {node.provider}/{node.model} "
                    f"-> переключение на {nxt.provider}/{nxt.model}]"
                )
                if on_status:
                    on_status(notice)
            continue

        detail = " | ".join(errors[:6]) if errors else "нет ответа"
        raise RuntimeError(
            "Все бесплатные LLM API недоступны или исчерпаны (" + detail + "). "
            "Добавьте бесплатный ключ: /apikey groq <ключ> (или gemini / openrouter), "
            "либо подключите Colab: /colab <url>."
        )


_DEFAULT_ROUTER: FreeLLMRouter | None = None
_ROUTER_SINGLETON_LOCK = threading.Lock()


def get_free_router() -> FreeLLMRouter:
    global _DEFAULT_ROUTER
    with _ROUTER_SINGLETON_LOCK:
        if _DEFAULT_ROUTER is None:
            _DEFAULT_ROUTER = FreeLLMRouter()
        return _DEFAULT_ROUTER
