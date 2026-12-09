"""Shared Markdown -> DOCX builder used by make_docx and the PDF pipeline."""

from __future__ import annotations

import re
from pathlib import Path


def markdown_to_docx(lines: list[str], target: Path) -> tuple[int, int]:
    """Build a real .docx from Markdown-ish lines.

    Supported: `#`/`##`/`###` headings, `-`/`*` bullets, `1.` numbered
    lists, pipe tables and plain paragraphs. Returns
    ``(paragraphs, tables)`` for verification.
    """

    from docx import Document

    body = [line.rstrip("\n") for line in lines]
    while body and body[-1].strip() in (
        "end_of_docx",
        "end_of_xlsx",
        "end_of_pptx",
        "```",
        "EOF",
        "end_of_file",
    ):
        body.pop()

    document = Document()
    index = 0
    table_count = 0
    while index < len(body):
        stripped = body[index].strip()
        if not stripped:
            index += 1
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            rows: list[list[str]] = []
            while index < len(body) and body[index].strip().startswith("|"):
                row = body[index].strip().strip("|")
                cells = [cell.strip() for cell in row.split("|")]
                if not all(set(cell) <= set("-: ") for cell in cells):
                    rows.append(cells)
                index += 1
            if rows:
                width = max(len(row) for row in rows)
                table = document.add_table(rows=len(rows), cols=width)
                try:
                    table.style = "Light List Accent 1"
                except Exception:
                    pass
                for row_index, row in enumerate(rows):
                    for col_index in range(width):
                        value = row[col_index] if col_index < len(row) else ""
                        table.rows[row_index].cells[col_index].text = value
                table_count += 1
            continue
        if stripped.startswith("#"):
            level = min(3, len(stripped) - len(stripped.lstrip("#")))
            text = stripped[level:].strip()
            if text:
                document.add_heading(text, level=level)
            index += 1
            continue
        if stripped.startswith(("- ", "* ")):
            document.add_paragraph(stripped[2:].strip(), style="List Bullet")
            index += 1
            continue
        if re.match(r"^\d+[.)]\s+", stripped):
            text = re.sub(r"^\d+[.)]\s+", "", stripped)
            document.add_paragraph(text, style="List Number")
            index += 1
            continue
        document.add_paragraph(stripped.replace("**", "").replace("__", ""))
        index += 1

    target.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(target))

    check = Document(str(target))
    paragraphs = len([p for p in check.paragraphs if p.text.strip()])
    return paragraphs, table_count
