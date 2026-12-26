"""`glob` tool: find file paths by glob pattern.

Provenance: reimplemented in Python from
https://github.com/sst/opencode (MIT licence, commit 7494995)
`packages/core/src/tool/plugin/glob.ts`.
"""

from __future__ import annotations

import glob as globlib
import os
from pathlib import Path
from typing import Any

from .registry import (
    Tool,
    ToolContext,
    ToolFailure,
    ToolResult,
    optional_bool,
    optional_int,
    optional_string,
    require_string,
)

DEFAULT_SEARCH_LIMIT = 100


def _matches_hidden(path_text: str) -> bool:
    return any(part.startswith(".") and part not in {".", ".."} for part in path_text.replace("\\", "/").split("/"))


def _glob(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    pattern = require_string(args, "pattern")
    if not pattern.strip():
        raise ToolFailure("pattern must not be empty")
    search_path = optional_string(args, "path", default=".") or "."
    hidden = optional_bool(args, "hidden", default=False)
    limit = optional_int(args, "limit", default=DEFAULT_SEARCH_LIMIT, minimum=1) or DEFAULT_SEARCH_LIMIT

    root = ctx.resolve_path(search_path)
    if not root.exists():
        raise ToolFailure(f"File not found: {search_path}")
    if not root.is_dir():
        raise ToolFailure(f"Search path is not a directory: {search_path}")
    if os.path.isabs(pattern):
        raise ToolFailure(f"Invalid glob in pattern {pattern}")

    try:
        try:
            raw_matches = globlib.glob(
                pattern, root_dir=str(root), recursive=True, include_hidden=hidden
            )
        except TypeError:  # Python 3.10 fallback (no include_hidden parameter)
            raw_matches = globlib.glob(pattern, root_dir=str(root), recursive=True)
    except (ValueError, NotImplementedError, OSError) as exc:
        raise ToolFailure(f"Invalid glob in pattern {pattern}: {exc}") from exc

    entries: list[str] = []
    seen: set[str] = set()
    for raw_match in sorted(raw_matches):
        item = (root / raw_match).resolve(strict=False)
        if not item.is_file():
            continue
        try:
            relative_to_root = item.relative_to(root).as_posix()
        except ValueError:
            relative_to_root = Path(raw_match).as_posix()
        if not hidden and _matches_hidden(relative_to_root):
            continue
        if not ctx.allow_external_paths:
            try:
                item.relative_to(ctx.workspace)
            except ValueError:
                continue
        try:
            display = item.relative_to(ctx.workspace).as_posix()
        except ValueError:
            display = os.path.relpath(item, ctx.workspace).replace(os.sep, "/")
        if display in seen:
            continue
        seen.add(display)
        entries.append(display)

    truncated = len(entries) > limit
    entries = entries[:limit]
    lines = ["No files found"] if not entries else entries
    if truncated:
        lines.extend(
            [
                "",
                f"(Results are truncated: showing first {len(entries)} results. "
                "Consider using a more specific path or pattern.)",
            ]
        )
    return ToolResult(
        "\n".join(lines),
        metadata={"count": len(entries), "truncated": truncated},
    )


def build_tool() -> Tool:
    return Tool(
        name="glob",
        aliases=("glob_files",),
        description='Search file paths using a glob pattern (examples: "**/*.ts", "src/**/*.tsx").',
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern to match files against"},
                "path": {
                    "type": "string",
                    "description": "Directory to search. Defaults to the current working directory.",
                },
                "hidden": {
                    "type": "boolean",
                    "description": "Include hidden files and directories (default: false).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Maximum number of matching files to return (default 100)",
                },
            },
            "required": ["pattern"],
        },
        handler=_glob,
    )
