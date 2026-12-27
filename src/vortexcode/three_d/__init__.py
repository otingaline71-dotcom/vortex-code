"""VortexCode 3D games — AI scene builder, offline WebGL engine and game manager."""

from __future__ import annotations

from .builder import (
    HTML_GAME_SYSTEM_PROMPT,
    SCENE_SYSTEM_PROMPT,
    fallback_scene_from_prompt,
    generate_html_game_with_ai_detailed,
    generate_scene_with_ai,
    generate_scene_with_ai_detailed,
    scene_from_data,
    scene_from_text,
    should_build_html,
)
from .manager import (
    ThreeDError,
    ThreeDGameManager,
    ThreeDGameNotFound,
    create_game_manager,
    resolve_games_root,
    slugify,
)
from .models import Game3DRecord, Scene, SceneObject

__all__ = [
    "Game3DRecord",
    "HTML_GAME_SYSTEM_PROMPT",
    "SCENE_SYSTEM_PROMPT",
    "Scene",
    "SceneObject",
    "ThreeDError",
    "ThreeDGameManager",
    "ThreeDGameNotFound",
    "create_game_manager",
    "fallback_scene_from_prompt",
    "generate_html_game_with_ai_detailed",
    "generate_scene_with_ai",
    "generate_scene_with_ai_detailed",
    "resolve_games_root",
    "scene_from_data",
    "scene_from_text",
    "should_build_html",
    "slugify",
]
