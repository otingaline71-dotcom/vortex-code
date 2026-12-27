"""Pydantic models for simple WebGL 3D games in VortexCode."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_color(value: str, field_name: str) -> str:
    text = str(value or "").strip()
    if not _HEX_RE.match(text):
        raise ValueError(f"{field_name} must be a hex color like #89b4fa")
    return text.lower()


def _check_vec3(value: Any, field_name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{field_name} must contain exactly 3 numbers")
    try:
        result = [float(item) for item in value]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must contain numbers") from exc
    if any(abs(item) > 10_000 for item in result):
        raise ValueError(f"{field_name} values are out of range")
    return result


class SceneObject(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = ""
    kind: Literal["box", "sphere", "pyramid", "cylinder"] = "box"
    position: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    scale: list[float] = Field(default_factory=lambda: [1.0, 1.0, 1.0])
    color: str = "#89b4fa"
    rotation_y: float = 0.0  # degrees
    spin: float = 0.0  # degrees per second
    collectible: bool = False
    solid: bool = True
    goal: bool = False
    enemy: bool = False
    label: str = ""

    @field_validator("position", "scale")
    @classmethod
    def _validate_vec3(cls, value: Any, info: Any) -> list[float]:
        result = _check_vec3(value, info.field_name)
        if info.field_name == "scale":
            # Allow flat/negative-ish UI values but keep usable dimensions.
            result = [max(0.05, abs(item)) for item in result]
        return result

    @field_validator("color")
    @classmethod
    def _validate_color(cls, value: str) -> str:
        return _check_color(value, "color")


class Scene(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = ""
    sky_color: str = "#1e1e2e"
    ground_color: str = "#313244"
    ambient: float = Field(default=0.45, ge=0.0, le=1.0)
    player_start: list[float] = Field(default_factory=lambda: [0.0, 0.0, 6.0])
    player_speed: float = Field(default=6.0, gt=0.0, le=40.0)
    jump_velocity: float = Field(default=8.5, gt=0.0, le=40.0)
    gravity: float = Field(default=22.0, gt=0.0, le=120.0)
    camera_mode: Literal["third", "first"] = "third"
    goal: Literal["collect", "reach", "showcase", "shooter"] = "collect"
    goal_text: str = ""
    # Shooter / CS-style settings (used when goal == "shooter").
    kills_to_win: int = Field(default=10, ge=0, le=1000)
    player_health: int = Field(default=100, ge=1, le=1000)
    enemy_health: int = Field(default=60, ge=1, le=1000)
    enemy_speed: float = Field(default=2.4, gt=0.0, le=30.0)
    enemy_damage: int = Field(default=8, ge=1, le=1000)
    weapon_damage: int = Field(default=34, ge=1, le=1000)
    fire_cooldown: float = Field(default=0.14, gt=0.0, le=5.0)
    magazine_size: int = Field(default=30, ge=1, le=500)
    reload_time: float = Field(default=1.4, gt=0.0, le=10.0)
    objects: list[SceneObject] = Field(default_factory=list)

    @field_validator("sky_color", "ground_color")
    @classmethod
    def _validate_scene_color(cls, value: str, info: Any) -> str:
        return _check_color(value, info.field_name)

    @field_validator("player_start")
    @classmethod
    def _validate_start(cls, value: Any) -> list[float]:
        return _check_vec3(value, "player_start")


class Game3DRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slug: str
    name: str
    description: str = ""
    format: Literal["scene", "html"] = "scene"
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    scene: Scene

    def summary(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "format": self.format,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "objects": len(self.scene.objects),
            "goal": "custom" if self.format == "html" else self.scene.goal,
            "camera_mode": self.scene.camera_mode,
        }
