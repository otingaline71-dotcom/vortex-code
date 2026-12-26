"""`edit` tool: exact text replacement with OpenCode-compatible semantics.

Provenance: matching, line-ending preservation and failure messages are adapted
from https://github.com/sst/opencode (MIT licence, commit 7494995)
`packages/core/src/tool/plugin/edit.ts`.

Key behaviours preserved:
- oldString and newString must differ; oldString must not be empty;
- oldString must match exactly once unless replaceAll is true;
- if oldString is not found the call fails;
- typographic quote/dash/space variants are retried after an exact miss;
- a line-based fallback ignores trailing whitespace per line;
- LF/CRLF endings in untouched regions are preserved.
"""

from __future__ import annotations

import bisect
import re
from typing import Any, Callable

from .registry import (
    Tool,
    ToolContext,
    ToolFailure,
    ToolResult,
    optional_bool,
    require_string,
)

CRLF = "\r\n"

_TRANSLATION = str.maketrans(
    {
        **{ord(ch): "'" for ch in "\u2018\u2019\u201a\u201b"},
        **{ord(ch): '"' for ch in "\u201c\u201d\u201e\u201f"},
        **{ord(ch): "-" for ch in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"},
        **{ord(ch): " " for ch in "\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000"},
    }
)


def _normalize_for_match(value: str) -> str:
    return value.translate(_TRANSLATION)


def _find_occurrences(content: str, search: str) -> list[tuple[int, int]]:
    if search == "":
        return []
    result: list[tuple[int, int]] = []
    offset = 0
    while True:
        found = content.find(search, offset)
        if found == -1:
            return result
        result.append((found, found + len(search)))
        offset = found + len(search)


def _find_line_occurrences(content: str, search: str) -> list[tuple[int, int]]:
    trailing_newline = search.endswith("\n")
    expected = search.split("\n")
    if trailing_newline:
        expected.pop()
    if not expected:
        return []

    lines: list[tuple[int, int, str, int, bool]] = []
    for match in re.finditer(r"[^\n]*(?:\n|$)", content):
        raw = match.group(0)
        if raw == "":
            continue
        has_newline = raw.endswith("\n")
        text = raw[:-1] if has_newline else raw
        content_end = match.start() + len(text) - (1 if text.endswith("\r") else 0)
        lines.append((match.start(), match.end(), text, content_end, has_newline))

    candidates: list[tuple[int, int]] = []
    for index in range(0, len(lines) - len(expected) + 1):
        actual = lines[index : index + len(expected)]
        if len(actual) != len(expected):
            continue
        if not all(
            _normalize_for_match(item[2].rstrip()) == _normalize_for_match(expected[line_index].rstrip())
            for line_index, item in enumerate(actual)
        ):
            continue
        last = actual[-1]
        if trailing_newline and not last[4]:
            continue
        start = actual[0][0]
        end = last[1] if trailing_newline else last[3]
        candidates.append((start, end))

    result: list[tuple[int, int]] = []
    for candidate in candidates:
        if any(candidate[1] > existing[0] and candidate[0] < existing[1] for existing in result):
            continue
        result.append(candidate)
    return result


def _line_ending(text: str, fallback: str) -> str:
    if CRLF not in text:
        return "\n" if "\n" in text else fallback
    crlf_count = text.count(CRLF)
    lf_count = text.count("\n") - crlf_count
    if crlf_count == lf_count:
        return fallback
    return CRLF if crlf_count > lf_count else "\n"


def _has_bare_lf(text: str) -> bool:
    index = text.find("\n")
    while index != -1:
        if index == 0 or text[index - 1] != "\r":
            return True
        index = text.find("\n", index + 1)
    return False


def _align_lines(before: list[str], after: list[str]) -> list[int | None]:
    """Map each `after` line to a `before` line using an LCS alignment."""
    width = len(after) + 1
    table = [0] * ((len(before) + 1) * width)
    for i in range(len(before) - 1, -1, -1):
        row = i * width
        next_row = (i + 1) * width
        for j in range(len(after) - 1, -1, -1):
            if before[i] == after[j]:
                table[row + j] = table[next_row + j + 1] + 1
            else:
                table[row + j] = max(table[next_row + j], table[row + j + 1])

    result: list[int | None] = [None] * len(after)
    gap_before: list[int] = []
    gap_after: list[int] = []

    def flush() -> None:
        for k, after_index in enumerate(gap_after):
            if k < len(gap_before):
                result[after_index] = gap_before[k]
        gap_before.clear()
        gap_after.clear()

    i = 0
    j = 0
    while i < len(before) and j < len(after):
        if before[i] == after[j]:
            flush()
            result[j] = i
            i += 1
            j += 1
            continue
        if table[(i + 1) * width + j] >= table[i * width + j + 1]:
            gap_before.append(i)
            i += 1
        else:
            gap_after.append(j)
            j += 1
    while i < len(before):
        gap_before.append(i)
        i += 1
    while j < len(after):
        gap_after.append(j)
        j += 1
    flush()
    return result


def _with_region_endings(region: str, replacement: str, fallback: str) -> str:
    if "\n" not in replacement:
        return replacement
    if "\n" not in region:
        return replacement if fallback == "\n" else replacement.replace("\n", fallback)
    if fallback == "\n" and CRLF not in region:
        return replacement
    if fallback == CRLF and not _has_bare_lf(region):
        return replacement.replace("\n", CRLF)

    before = re.split(r"\r?\n", region)
    endings = [match.group(0) for match in re.finditer(r"\r?\n", region)]
    after = replacement.split("\n")
    key = lambda line: _normalize_for_match(line.rstrip())
    source = _align_lines([key(line) for line in before], [key(line) for line in after])

    parts: list[str] = []
    for index, line in enumerate(after):
        if index == len(after) - 1:
            parts.append(line)
            continue
        source_index = source[index]
        ending = fallback if source_index is None else (endings[source_index] if source_index < len(endings) else fallback)
        parts.append(line + ending)
    return "".join(parts)


def _count_before(positions: list[int], offset: int) -> int:
    return bisect.bisect_left(positions, offset)


def _match_view(
    source: str, old_string: str, new_string: str
) -> tuple[list[tuple[int, int]], Callable[[int, int], str]]:
    has_cr = "\r" in source
    view = source.replace(CRLF, "\n") if has_cr else source
    search = old_string.replace(CRLF, "\n")
    replacement = new_string.replace(CRLF, "\n")

    exact = _find_occurrences(view, search)
    unicode_matches = [] if exact else _find_occurrences(_normalize_for_match(view), _normalize_for_match(search))
    trailing = [] if (exact or unicode_matches) else _find_line_occurrences(view, search)
    found = exact or unicode_matches or trailing

    if not has_cr:
        return found, lambda _index, _match: replacement

    removed: list[int] = []
    crlf_index = 0
    for match in re.finditer(r"\r\n", source):
        removed.append(match.start() - crlf_index)
        crlf_index += 1
    mapped = [
        (
            start + _count_before(removed, start),
            end + _count_before(removed, end),
        )
        for start, end in found
    ]
    file_ending = _line_ending(source, "\n")

    def replace(_index: int, match: tuple[int, int]) -> str:
        region = source[match[0] : match[1]]
        return _with_region_endings(region, replacement, _line_ending(region, file_ending))

    return mapped, replace


def _miss_hint(source: str, old_string: str, new_string: str) -> str | None:
    view = source.replace(CRLF, "\n")
    replacement = new_string.replace(CRLF, "\n")
    if len(replacement.strip()) >= 20 and _normalize_for_match(replacement) in _normalize_for_match(view):
        return "newString is already in the file, so this edit may already be applied."

    def key(line: str) -> str:
        return re.sub(r"\s+", " ", _normalize_for_match(line)).strip()

    def distinct(line: str) -> bool:
        return any(ch.isalnum() for ch in line)

    lines = view.split("\n")
    positions: dict[str, list[int]] = {}
    for index, line in enumerate(lines):
        value = key(line)
        if not distinct(value):
            continue
        positions.setdefault(value, []).append(index)

    search = old_string.replace(CRLF, "\n").split("\n")
    votes: dict[int, int] = {}
    wanted = 0
    for offset, line in enumerate(search):
        value = key(line)
        if not distinct(value):
            continue
        wanted += 1
        for index in positions.get(value, []):
            start = index - offset
            votes[start] = votes.get(start, 0) + 1
    if wanted == 0 or not votes:
        return None
    start, count = max(votes.items(), key=lambda item: item[1])
    if count == 0 or count * 2 < wanted:
        return None
    matched: list[int] = []
    for offset, line in enumerate(search):
        value = key(line)
        index = start + offset
        if value != "" and 0 <= index < len(lines) and key(lines[index]) == value:
            matched.append(index)
    if not matched:
        return None
    first_line = matched[0]
    last_line = min(matched[-1] + 1, first_line + 12)
    hint_lines = ["The closest lines in the file:"]
    for index in range(first_line, last_line):
        line = lines[index]
        clipped = line[:200] + "…" if len(line) > 200 else line
        hint_lines.append(f"{index + 1}: {clipped}")
    return "\n".join(hint_lines)


def _edit(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    raw_path = require_string(args, "path", "filePath", "file_path")
    old_string = require_string(args, "oldString", "old_string")
    new_string = require_string(args, "newString", "new_string")
    replace_all = optional_bool(args, "replaceAll", "replace_all", default=False)

    if old_string == new_string:
        raise ToolFailure("No changes to apply: oldString and newString are identical.")
    if old_string == "":
        raise ToolFailure("oldString must not be empty. Use write to create or overwrite a file.")

    target = ctx.resolve_path(raw_path)
    if not target.exists():
        raise ToolFailure(f"File not found: {raw_path}")
    if target.is_dir():
        raise ToolFailure(f"Path is a directory, not a file: {raw_path}")
    try:
        with open(target, "r", encoding="utf-8", newline="") as handle:
            source = handle.read()
    except UnicodeDecodeError as exc:
        raise ToolFailure(f"Unable to edit {raw_path}: file is not valid UTF-8") from exc
    except OSError as exc:
        raise ToolFailure(f"Unable to edit {raw_path}: {exc}") from exc

    endings_only = old_string.replace("\r", "") == new_string.replace("\r", "")
    if endings_only:
        matches = _find_occurrences(source, old_string)
        replace = lambda _index, _match: new_string
    else:
        matches, replace = _match_view(source, old_string, new_string)

    replacements = len(matches)
    if replacements == 0:
        hint = _miss_hint(source, old_string, new_string)
        message = (
            f"Could not find oldString in {raw_path}. It must match exactly, "
            "including whitespace and indentation."
        )
        if hint:
            message += f"\n\n{hint}"
        raise ToolFailure(message)
    if replacements > 1 and not replace_all:
        raise ToolFailure(
            f"Found {replacements} matches for oldString, but expected exactly one. "
            "Add more surrounding context to make oldString unique, or set replaceAll "
            "to true to replace every occurrence."
        )

    selected = matches if replace_all else matches[:1]
    parts: list[str] = []
    last = 0
    for index, match in enumerate(selected):
        parts.append(source[last : match[0]])
        parts.append(replace(index, match))
        last = match[1]
    parts.append(source[last:])
    replaced = "".join(parts)

    if replaced == source:
        if endings_only:
            raise ToolFailure(f"No changes to apply: {raw_path} already has those line endings.")
        raise ToolFailure(
            f"No changes to apply: the edit leaves {raw_path} unchanged. "
            "Line endings follow the file; to change them, write \\r explicitly in "
            "oldString or newString."
        )

    try:
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(replaced)
    except OSError as exc:
        raise ToolFailure(f"Unable to edit {raw_path}: {exc}") from exc

    suffix = "" if replacements == 1 else "s"
    return ToolResult(
        f"Edited {raw_path} ({replacements} replacement{suffix})",
        metadata={"replacements": replacements, "path": raw_path},
    )


def build_tool() -> Tool:
    return Tool(
        name="edit",
        aliases=("edit_file",),
        description=(
            "Edit the contents of a file by finding and replacing exact text. When editing text "
            "from Read output, preserve the exact indentation (tabs or spaces) and omit the "
            "line-number prefix. Write line breaks as \\n; existing CRLF or LF line endings are "
            "matched and preserved. To change line endings themselves, make oldString and "
            "newString differ only in \\r. If there is no exact match, the edit retries while "
            "ignoring typographic quote, dash, and space variants, then trailing whitespace on "
            "each line. The edit fails if oldString is not found. By default, oldString must "
            "identify a UNIQUE location. Multiple matches FAIL unless replaceAll is true."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File to edit"},
                "oldString": {"type": "string", "description": "Exact text to find and replace"},
                "newString": {
                    "type": "string",
                    "description": "Text to replace oldString with (must differ from oldString)",
                },
                "replaceAll": {
                    "type": "boolean",
                    "description": (
                        "Whether to replace every occurrence of oldString. When false, oldString "
                        "must match exactly once. Defaults to false."
                    ),
                },
            },
            "required": ["path", "oldString", "newString"],
        },
        handler=_edit,
    )
