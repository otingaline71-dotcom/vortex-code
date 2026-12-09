"""PowerPoint (.pptx) creation from Markdown via python-pptx."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _load_pptx() -> tuple[Any, Any, Any]:
    """Import python-pptx lazily so an on-the-fly install is picked up."""
    from pptx import Presentation
    from pptx.util import Inches, Pt

    return Presentation, Inches, Pt


def markdown_to_pptx(lines: list[str], target: Path) -> tuple[int, int]:
    """Build a .pptx presentation from Markdown.

    Slide grammar::

        ## Заголовок слайда            <- new slide
        - маркер
        1. нумерованный пункт
        | a | b |                     <- table
        | 1 | 2 |
        image: <путь к png/jpg>       <- picture
        notes: заметки докладчика     <- speaker notes
        (пустая строка)               <- paragraph break inside a slide

    Returns ``(slides, shapes)``.
    """
    Presentation, Inches, Pt = _load_pptx()

    body = [line.rstrip("\n") for line in lines]
    while body and body[-1].strip() in (
        "end_of_pptx",
        "end_of_docx",
        "```",
        "EOF",
        "end_of_file",
    ):
        body.pop()

    prs = Presentation()
    try:
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)
    except Exception:
        pass

    slide = None
    title_placeholder = None
    content_placeholder = None
    notes_slide = None
    bullets: list[tuple[str, int]] = []
    table_rows: list[list[str]] | None = None
    total_shapes = 0
    slide_count = 0
    first_slide = True

    def flush_slide() -> None:
        nonlocal slide, title_placeholder, content_placeholder, bullets, table_rows, notes_slide, total_shapes, slide_count, first_slide

        if slide is None:
            return
        if content_placeholder is None:
            content_placeholder = _ensure_content_placeholder(slide)
        if table_rows:
            try:
                width = max(len(row) for row in table_rows)
                n_rows = min(len(table_rows), 10)
                n_cols = min(width, 6)
                left = Inches(0.7)
                top = Inches(1.6)
                table_width = Inches(12.0)
                table_height = Inches(0.35 * n_rows)
                graphic_frame = slide.shapes.add_table(
                    n_rows, n_cols, left, top, table_width, table_height
                )
                table = graphic_frame.table
                for r, row in enumerate(table_rows[:n_rows]):
                    for c in range(n_cols):
                        value = row[c] if c < len(row) else ""
                        table.cell(r, c).text = value
                total_shapes += 1
            except Exception:
                for row in table_rows:
                    content_placeholder.text += "\n" + " | ".join(row)
        elif bullets and content_placeholder is not None:
            text_frame = content_placeholder.text_frame
            text_frame.text = ""
            for idx, (text, level) in enumerate(bullets[:12]):
                paragraph = text_frame.paragraphs[0] if idx == 0 else text_frame.add_paragraph()
                paragraph.text = text
                paragraph.level = max(0, min(level, 4))
                try:
                    paragraph.font.size = Pt(24 if level == 0 else 20)
                except Exception:
                    pass
            total_shapes += len(bullets[:12])
        slide_count += 1
        first_slide = False

    for line in body:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("## "):
            flush_slide()
            if first_slide:
                layout = prs.slide_layouts[0]  # Title Slide
            else:
                layout = prs.slide_layouts[1]  # Title and Content
            slide = prs.slides.add_slide(layout)
            notes_slide = slide.notes_slide
            title_placeholder = slide.shapes.title
            content_placeholder = None
            title_placeholder.text = stripped[3:].strip()[:200]
            bullets = []
            table_rows = None
            continue
        if slide is None:
            slide = prs.slides.add_slide(prs.slide_layouts[0])
            notes_slide = slide.notes_slide
            title_placeholder = slide.shapes.title
            title_placeholder.text = "Презентация"
            content_placeholder = None
            bullets = []
            table_rows = None
        if stripped.startswith("notes:") or stripped.startswith("> notes:"):
            if notes_slide is not None:
                notes_slide.notes_text_frame.text = stripped.split(":", 1)[1].strip()
            continue
        if stripped.startswith("image:") or stripped.startswith("![") or (stripped.startswith("!") and "](" in stripped):
            raw = stripped.split(":", 1)[1].strip() if stripped.startswith("image:") else stripped[2:].split("](")[1].rstrip(")")
            try:
                slide.shapes.add_picture(raw, Inches(0.7), Inches(1.6), height=Inches(4.5))
                total_shapes += 1
            except Exception:
                if content_placeholder is None:
                    content_placeholder = _ensure_content_placeholder(slide)
                content_placeholder.text += f"\n[изображение: {raw}]"
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if all(set(cell) <= set("-: ") for cell in cells):
                continue
            if table_rows is None:
                table_rows = []
            table_rows.append(cells)
            continue
        if stripped.startswith(("- ", "* ")):
            bullets.append((stripped[2:].strip(), 0))
            continue
        if stripped.startswith(("  - ", "    - ", "\t- ")):
            bullets.append((stripped.lstrip(" -\t"), 1))
            continue
        if re_numbered(stripped):
            bullets.append((stripped.split(".", 1)[1].strip(), 0))
            continue
        if content_placeholder is None:
            content_placeholder = _ensure_content_placeholder(slide)
        content_placeholder.text += ("\n" if content_placeholder.text else "") + stripped

    flush_slide()

    if slide_count == 0:
        raise ValueError("Пустая презентация: нужен хотя бы один слайд (`## Заголовок`).")

    target.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(target))

    check = Presentation(str(target))
    return len(check.slides), total_shapes


def _ensure_content_placeholder(slide):
    try:
        return slide.placeholders[1]
    except Exception:
        box = slide.shapes.add_textbox(Inches(0.7), Inches(1.6), Inches(12.0), Inches(5.4))
        box.text_frame.text = ""
        return box


def re_numbered(text: str) -> bool:
    parts = text.split(".", 1)
    if len(parts) != 2:
        return False
    head = parts[0].strip()
    return head.isdigit() and 1 <= int(head) <= 99
