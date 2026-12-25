"""Glue between the agent/model configuration and the AI Model Center."""

from __future__ import annotations

from typing import Any

from vortexcode.agent.models import RegistryModelConfig


def apply_registry_override(cfg: Any) -> Any:
    """Use the active Model Center model for chat/agent turns when one is selected.

    If no model is activated, the existing Colab bridge / free-pool behavior is
    preserved untouched. Explicit ``/colab`` or free-router selection clears the
    active registry model, so legacy flows keep working.
    """

    try:
        from . import paths

        if not paths.registry_file().exists():
            return cfg
        from . import get_center

        center = get_center()
        active = center.registry.get_active()
        if active is None:
            return cfg
        if getattr(cfg, "model", None) is not None and getattr(cfg.model, "type", "") == "human":
            return cfg
        generation = center.settings_store.load().generation
        if str((active.config or {}).get("brand") or "").strip():
            from vortexcode.aaron.branding import apply_brand_to_system_prompt

            templates = getattr(cfg, "templates", None)
            if templates is not None and hasattr(templates, "system_template"):
                templates.system_template = apply_brand_to_system_prompt(templates.system_template)
        cfg.model = RegistryModelConfig(
            name=active.name,
            model_id=active.id,
            temperature=generation.temperature,
            top_p=generation.top_p,
            max_tokens=generation.max_tokens,
            num_ctx=generation.num_ctx,
        )
        return cfg
    except Exception:
        return cfg
