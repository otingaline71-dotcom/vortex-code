"""`write` tool: create or overwrite a file.

Provenance: reimplemented in Python from
https://github.com/sst/opencode (MIT licence, commit 7494995)
`packages/core/src/tool/plugin/write.ts`.
"""

from __future__ import annotations

from typing import Any

from .registry import Tool, ToolContext, ToolFailure, ToolResult, require_string


def _write(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    raw_path = require_string(args, "path", "filePath", "file_path")
    content = require_string(args, "content")
    target = ctx.resolve_path(raw_path)
    if target.exists() and target.is_dir():
        raise ToolFailure(f"Path is a directory, not a file: {raw_path}")
    existed = target.exists()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
    except OSError as exc:
        raise ToolFailure(f"Unable to write {raw_path}: {exc}") from exc
    action = "Wrote" if existed else "Created"
    return ToolResult(f"{action} file successfully: {raw_path}")


def build_tool() -> Tool:
    return Tool(
        name="write",
        aliases=("write_file",),
        description=(
            "Writes a file to the local filesystem, overwriting if one exists. Missing parent "
            "directories are created automatically. Use this tool to create new files or "
            "overwrite existing files. For partial changes, use the edit tool instead."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the file to write to"},
                "content": {"type": "string", "description": "Content to write to the file"},
            },
            "required": ["path", "content"],
        },
        handler=_write,
    )
