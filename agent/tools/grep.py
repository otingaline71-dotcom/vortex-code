"""`grep` tool: search file contents using regex or literal text.

Provenance: reimplemented in Python from
https://github.com/sst/opencode (MIT licence, commit 7494995)
`packages/core/src/tool/plugin/grep.ts`.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import Any

from .glob import DEFAULT_SEARCH_LIMIT, _matches_hidden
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

MAX_LINE_CHARS = 2000


def _iter_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
        for filename in sorted(filenames):
            if filename.startswith("."):
                continue
            files.append(Path(dirpath) / filename)
    return files


def _grep(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    pattern = require_string(args, "pattern")
    if pattern == "":
        raise ToolFailure("Pattern must not be empty")
    search_path = optional_string(args, "path", default=".") or "."
    include = optional_string(args, "include")
    literal = optional_bool(args, "literal", default=False)
    case_sensitive = optional_bool(args, "caseSensitive", "case_sensitive", default=True)
    limit = optional_int(args, "limit", default=DEFAULT_SEARCH_LIMIT, minimum=1) or DEFAULT_SEARCH_LIMIT

    root = ctx.resolve_path(search_path)
    if not root.exists():
        raise ToolFailure(f"File not found: {search_path}")

    regex_text = re.escape(pattern) if literal else pattern
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        regex = re.compile(regex_text, flags)
    except re.error as exc:
        raise ToolFailure(f"Invalid regex in pattern {pattern}: {exc}") from exc

    matches: list[tuple[str, int, str]] = []
    truncated = False
    for file_path in _iter_files(root):
        if not ctx.allow_external_paths:
            try:
                file_path.resolve(strict=False).relative_to(ctx.workspace)
            except ValueError:
                continue
        try:
            relative_to_root = (
                file_path.relative_to(root).as_posix() if root.is_dir() else file_path.name
            )
        except ValueError:
            relative_to_root = file_path.name
        try:
            display = file_path.relative_to(ctx.workspace).as_posix()
        except ValueError:
            display = os.path.relpath(file_path, ctx.workspace).replace(os.sep, "/")
        if include:
            if not (fnmatch.fnmatch(relative_to_root, include) or fnmatch.fnmatch(file_path.name, include)):
                continue
        try:
            raw = file_path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        for line_number, line in enumerate(text.splitlines(), start=1):
            if regex.search(line) is None:
                continue
            if len(matches) >= limit:
                truncated = True
                break
            display_line = line[:MAX_LINE_CHARS] + ("…" if len(line) > MAX_LINE_CHARS else "")
            matches.append((display, line_number, display_line))
        if truncated:
            break

    if not matches:
        output = "No matches found"
    else:
        lines = [f"Found {len(matches)} matches"]
        current = ""
        for path_text, line_number, line in matches:
            if path_text != current:
                if current:
                    lines.append("")
                lines.append(f"{path_text}:")
                current = path_text
            lines.append(f"  Line {line_number}: {line}")
        if truncated:
            lines.extend(
                [
                    "",
                    f"(Results are truncated: showing first {len(matches)} results. "
                    "Consider using a more specific path or pattern.)",
                ]
            )
        output = "\n".join(lines)

    return ToolResult(output, metadata={"count": len(matches), "truncated": truncated})


def build_tool() -> Tool:
    return Tool(
        name="grep",
        aliases=("search_files",),
        description=(
            "Search file contents using regular expression syntax or literal text matching. "
            "Use it to locate specific code, symbols, or text patterns, and narrow searches "
            "with path or include. Returns matching file paths, line numbers, and line previews."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Regular expression or literal text to match in file contents.",
                },
                "path": {
                    "type": "string",
                    "description": "File or directory to search. Defaults to the current working directory.",
                },
                "include": {
                    "type": "string",
                    "description": 'Glob pattern to filter files (for example, "*.js" or "*.{ts,tsx}")',
                },
                "literal": {
                    "type": "boolean",
                    "description": (
                        "Treat pattern as exact text instead of a regular expression (default false)."
                    ),
                },
                "caseSensitive": {
                    "type": "boolean",
                    "description": "Use case-sensitive matching (default true).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Maximum number of matching lines to return (default 100)",
                },
            },
            "required": ["pattern"],
        },
        handler=_grep,
    )
