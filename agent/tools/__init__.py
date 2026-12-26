"""Built-in tools for the Python OpenCode port.

Provenance: reimplemented in Python from the built-in tool plugins under
https://github.com/sst/opencode (MIT licence, commit 7494995),
`packages/core/src/tool/plugin/*.ts` and `packages/core/src/tool.ts`.
"""

from __future__ import annotations

from .registry import (
    Tool,
    ToolContext,
    ToolFailure,
    ToolRegistry,
    ToolResult,
    build_default_registry,
)

__all__ = [
    "Tool",
    "ToolContext",
    "ToolFailure",
    "ToolRegistry",
    "ToolResult",
    "build_default_registry",
]
