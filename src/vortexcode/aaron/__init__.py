"""Branded model «Аарон АИ» integration."""

from .branding import (
    AARON_CONTEXT_WINDOW,
    AARON_KEY_ALIAS,
    AARON_KEY_ENV,
    AARON_MAX_TOKENS,
    AARON_MODEL_ID,
    AARON_PRIZE_PREFIX,
    AARON_UPSTREAM_MODEL,
    BRAND_NAME,
    BrandStreamSanitizer,
    apply_brand_messages,
    apply_brand_to_system_prompt,
    sanitize_brand_text,
    sanitize_brand_value,
)
from .service import activate_prize_key, aaron_state, ensure_aaron_model

__all__ = [
    "AARON_CONTEXT_WINDOW",
    "AARON_KEY_ALIAS",
    "AARON_KEY_ENV",
    "AARON_MAX_TOKENS",
    "AARON_MODEL_ID",
    "AARON_PRIZE_PREFIX",
    "AARON_UPSTREAM_MODEL",
    "BRAND_NAME",
    "BrandStreamSanitizer",
    "activate_prize_key",
    "aaron_state",
    "apply_brand_messages",
    "apply_brand_to_system_prompt",
    "ensure_aaron_model",
    "sanitize_brand_text",
    "sanitize_brand_value",
]
