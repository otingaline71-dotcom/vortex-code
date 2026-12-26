"""Tool registry, schemas and execution boundary.

Provenance: adapted from OpenCode's tool registry/runtime under the MIT licence,
https://github.com/sst/opencode, commit 7494995:

- packages/core/src/tool.ts
- packages/core/src/tool/runtime.ts

The Python port keeps the same model-facing tool schema shape and returns
tool failures as model-visible error results instead of crashing the agent.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


class ToolFailure(Exception):
    """An expected tool error that should be shown to the model."""


@dataclass
class ToolResult:
    output: str
    is_error: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolContext:
    workspace: Path
    allow_external_paths: bool = False
    max_output_chars: int = 30_000
    session_id: str | None = None
    session_dir: Path | None = None
    background: dict[int, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.workspace = Path(self.workspace).expanduser().resolve(strict=False)
        if self.session_dir is not None:
            self.session_dir = Path(self.session_dir).expanduser()

    def resolve_path(self, raw_path: str | Path) -> Path:
        """Resolve a tool path, keeping it inside the workspace by default."""
        raw = str(raw_path).strip() or "."
        path = Path(raw).expanduser()
        candidate = path if path.is_absolute() else (self.workspace / path)
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise ToolFailure(f"Invalid path {raw!r}: {exc}") from exc
        if not self.allow_external_paths:
            try:
                resolved.relative_to(self.workspace)
            except ValueError as exc:
                raise ToolFailure(f"Path is outside the workspace: {raw}") from exc
        return resolved


ToolHandler = Callable[[dict[str, Any], ToolContext], ToolResult]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    aliases: tuple[str, ...] = ()

    def definition(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._aliases: dict[str, str] = {}
        self._order: list[str] = []

    def register(self, tool: Tool) -> None:
        if not tool.name or not tool.name.strip():
            raise ValueError("Tool name must not be empty")
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool
        self._order.append(tool.name)
        for alias in tool.aliases:
            if alias in self._aliases or alias in self._tools:
                raise ValueError(f"Tool alias already registered: {alias}")
            self._aliases[alias] = tool.name

    def names(self) -> list[str]:
        return list(self._order)

    def get(self, name: str) -> Tool | None:
        canonical = self._aliases.get(name, name)
        return self._tools.get(canonical)

    def definitions(self) -> list[dict[str, Any]]:
        return [self._tools[name].definition() for name in self._order]

    def describe(self) -> list[dict[str, str]]:
        return [
            {"name": name, "description": self._tools[name].description}
            for name in self._order
        ]

    def execute(self, name: str, arguments: Any, context: ToolContext) -> ToolResult:
        tool = self.get(name)
        if tool is None:
            return ToolResult(f"Error: Unknown tool: {name}", is_error=True)
        if isinstance(arguments, str):
            raw = arguments.strip()
            if not raw:
                parsed: Any = {}
            else:
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    return ToolResult(
                        f"Error: Invalid JSON arguments for tool {name}: {exc.msg}",
                        is_error=True,
                    )
        elif arguments is None:
            parsed = {}
        else:
            parsed = arguments
        if not isinstance(parsed, dict):
            return ToolResult(
                f"Error: Arguments for tool {name} must be a JSON object",
                is_error=True,
            )
        try:
            return tool.handler(parsed, context)
        except ToolFailure as exc:
            return ToolResult(f"Error: {exc}", is_error=True)
        except Exception as exc:  # keep the model loop alive on unexpected tool errors
            return ToolResult(f"Error executing {name}: {exc}", is_error=True)


def build_default_registry() -> ToolRegistry:
    from .edit import build_tool as build_edit
    from .glob import build_tool as build_glob
    from .grep import build_tool as build_grep
    from .read import build_tool as build_read
    from .shell import build_tool as build_shell
    from .write import build_tool as build_write

    registry = ToolRegistry()
    for factory in (build_read, build_write, build_edit, build_shell, build_glob, build_grep):
        registry.register(factory())
    return registry


# Small shared argument helpers used by tool modules -------------------------


def require_string(args: dict[str, Any], *names: str) -> str:
    for name in names:
        if name in args and args[name] is not None:
            value = args[name]
            if not isinstance(value, str):
                raise ToolFailure(f"{name} must be a string")
            return value
    raise ToolFailure(f"Missing required argument: {names[0]}")


def optional_string(args: dict[str, Any], *names: str, default: str | None = None) -> str | None:
    for name in names:
        if name in args and args[name] is not None:
            value = args[name]
            if not isinstance(value, str):
                raise ToolFailure(f"{name} must be a string")
            return value
    return default


def optional_int(args: dict[str, Any], *names: str, default: int | None = None, minimum: int = 1) -> int | None:
    for name in names:
        if name in args and args[name] is not None:
            value = args[name]
            if isinstance(value, bool):
                raise ToolFailure(f"{name} must be an integer")
            try:
                number = int(value)
            except (TypeError, ValueError) as exc:
                raise ToolFailure(f"{name} must be an integer") from exc
            if number < minimum:
                raise ToolFailure(f"{name} must be >= {minimum}")
            return number
    return default


def optional_bool(args: dict[str, Any], *names: str, default: bool = False) -> bool:
    for name in names:
        if name in args and args[name] is not None:
            value = args[name]
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {"true", "1", "yes"}:
                    return True
                if lowered in {"false", "0", "no"}:
                    return False
            raise ToolFailure(f"{name} must be a boolean")
    return default
