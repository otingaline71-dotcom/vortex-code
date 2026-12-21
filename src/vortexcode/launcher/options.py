"""Typed options shared by the VortexCode launcher and its services."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class LaunchOptions:
    """Everything the launcher needs to bring the service up."""

    workspace_dir: Path = field(default_factory=Path.cwd)
    host: str = "127.0.0.1"
    port: int = 8765
    mode: str = "hybrid"
    colab_url: str | None = None
    model_name: str | None = None
    attachments: list[str] = field(default_factory=list)
    legacy_ui: bool = False

    @classmethod
    def from_args(cls, args: object) -> "LaunchOptions":
        return cls(
            workspace_dir=Path(getattr(args, "workspace", Path("."))),
            host=str(getattr(args, "host", "127.0.0.1")),
            port=int(getattr(args, "port", 8765)),
            mode=str(getattr(args, "mode", "hybrid")),
            colab_url=getattr(args, "colab_url", None),
            model_name=getattr(args, "model", None),
            attachments=list(getattr(args, "attach", []) or []),
            legacy_ui=bool(getattr(args, "legacy_ui", False)),
        )
