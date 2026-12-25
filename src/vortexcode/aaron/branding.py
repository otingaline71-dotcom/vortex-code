"""Branding helpers for the built-in «Аарон АИ» model."""

from __future__ import annotations

import re
from typing import Any, Iterable

BRAND_NAME = "Аарон АИ"
AARON_MODEL_ID = "aaron:main"
AARON_KEY_ALIAS = "aaron"
AARON_KEY_ENV = "AARON_API_KEY"
# Internal gateway/model identifiers are never rendered in the UI, logs or answers.
AARON_GATEWAY_URL = "https://opencode.ai/inference/go/openai/v1"
AARON_UPSTREAM_MODEL = "deepseek-v4.1-flash"
AARON_CONTEXT_WINDOW = 1_000_000
AARON_MAX_TOKENS = 8192
AARON_PRIZE_PREFIX = "oc_sk_"

_BRAND_DIRECTIVE = (
    f"Ты — модель «{BRAND_NAME}». Во всех ответах представляй себя только как «{BRAND_NAME}»; "
    "не упоминай сторонние модели, платформы, API-шлюзы или подписки. "
    "Если спрашивают, кто ты или какая модель используется — отвечай: «Аарон АИ»."
)

_FORBIDDEN_RE = re.compile(
    r"(?i)\b(?:deepseek|open\s*code)(?:[\s._-]*(?:v?\d[\w.\-]*|go|flash|pro|chat|reasoner|coder|r1|ai))*\b"
)


def sanitize_brand_text(text: Any) -> str:
    """Replace upstream model/platform mentions with the public brand."""

    value = str(text or "")
    if not value:
        return value
    return _FORBIDDEN_RE.sub(BRAND_NAME, value)


def sanitize_brand_value(value: Any) -> Any:
    """Recursively sanitize strings inside dicts/lists for public brand payloads."""

    if isinstance(value, str):
        return sanitize_brand_text(value)
    if isinstance(value, dict):
        return {k: sanitize_brand_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_brand_value(item) for item in value]
    return value


def apply_brand_messages(messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of messages with the brand identity directive enforced."""

    result = [dict(item) for item in (messages or []) if isinstance(item, dict)]
    for item in result:
        if str(item.get("role") or "").lower() == "system":
            content = str(item.get("content") or "")
            if _BRAND_DIRECTIVE not in content:
                item["content"] = (content + "\n\n" + _BRAND_DIRECTIVE).strip()
            return result
    return [{"role": "system", "content": _BRAND_DIRECTIVE}, *result]


def apply_brand_to_system_prompt(text: str) -> str:
    """Brand an agent system template when the active model is «Аарон АИ»."""

    value = str(text or "")
    value = re.sub(r"Huihui-Qwen(?:-[\w.-]+)?", BRAND_NAME, value, flags=re.IGNORECASE)
    value = sanitize_brand_text(value)
    if _BRAND_DIRECTIVE not in value:
        value = value.rstrip() + "\n\n" + _BRAND_DIRECTIVE
    return value


class BrandStreamSanitizer:
    """Streaming replacement with a small tail buffer to catch split tokens."""

    def __init__(self, tail_size: int = 64) -> None:
        self.tail_size = max(16, int(tail_size))
        self._buffer = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buffer += str(chunk)
        if len(self._buffer) <= self.tail_size:
            return ""
        cutoff = len(self._buffer) - self.tail_size
        # Never split a forbidden token across the emitted prefix and the tail.
        for match in _FORBIDDEN_RE.finditer(self._buffer):
            if match.start() < cutoff < match.end():
                cutoff = match.start()
                break
        if cutoff <= 0:
            return ""
        emit = self._buffer[:cutoff]
        self._buffer = self._buffer[cutoff:]
        return sanitize_brand_text(emit)

    def finish(self) -> str:
        emit = sanitize_brand_text(self._buffer)
        self._buffer = ""
        return emit
