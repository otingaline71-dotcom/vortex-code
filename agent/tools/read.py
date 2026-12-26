"""`read` tool: read text files or directories with line numbers.

Provenance: reimplemented in Python from
https://github.com/sst/opencode (MIT licence, commit 7494995)
`packages/core/src/tool/plugin/read.ts` and
`packages/core/src/tool/read-filesystem.ts`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .registry import (
    Tool,
    ToolContext,
    ToolFailure,
    ToolResult,
    optional_int,
    require_string,
)

MAX_READ_LINES = 2000


def _decode_text(raw: bytes, path: str) -> str:
    if b"\x00" in raw[:4096]:
        raise ToolFailure(f"Unable to read binary file: {path}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolFailure(f"Unable to read {path}: file is not valid UTF-8 text") from exc


def _read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    raw_path = require_string(args, "path", "filePath", "file_path")
    offset = optional_int(args, "offset", default=1, minimum=1) or 1
    limit = optional_int(args, "limit", default=MAX_READ_LINES, minimum=1) or MAX_READ_LINES
    limit = min(limit, MAX_READ_LINES)

    target = ctx.resolve_path(raw_path)
    if not target.exists():
        raise ToolFailure(f"File not found: {raw_path}")

    if target.is_dir():
        try:
            entries = sorted(target.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise ToolFailure(f"Unable to read directory {raw_path}: {exc}") from exc
        selected = entries[offset - 1 : offset - 1 + limit]
        lines = [entry.name + ("/" if entry.is_dir() else "") for entry in selected]
        output = "\n".join(lines)
        return ToolResult(
            output,
            metadata={
                "kind": "directory",
                "count": len(lines),
                "truncated": len(entries) > offset - 1 + limit,
            },
        )

    if not target.is_file():
        raise ToolFailure(f"Path is not a regular file: {raw_path}")

    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise ToolFailure(f"Unable to read {raw_path}: {exc}") from exc
    text = _decode_text(raw, raw_path)
    lines = text.splitlines()
    selected = lines[offset - 1 : offset - 1 + limit]
    rendered = [f"{index}: {line}" for index, line in enumerate(selected, start=offset)]
    output = "\n".join(rendered)
    return ToolResult(
        output,
        metadata={
            "kind": "file",
            "line_count": len(lines),
            "returned_lines": len(selected),
            "offset": offset,
            "limit": limit,
            "truncated": offset - 1 + limit < len(lines),
        },
    )


def build_tool() -> Tool:
    return Tool(
        name="read",
        aliases=("read_file",),
        description=(
            "Read the contents of a file or directory. Text files are returned with each line "
            "prefixed by its 1-based line number as <line>: <content>. Directory entries are "
            "returned one per line. Use offset and limit to read large files or directories "
            "in sections (default and cap: 2000 lines)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File or directory to read"},
                "offset": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "The line or directory entry to start reading from (1-based)",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_READ_LINES,
                    "description": "The maximum number of lines or directory entries to read (default 2000)",
                },
            },
            "required": ["path"],
        },
        handler=_read,
    )
