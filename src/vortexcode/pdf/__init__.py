"""PDF toolkit built on pypdf: info, merge, split, extract, rotate, text/tables, annotations and PDF creation."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from vortexcode.docs.convert import docx_to_pdf, pdf_to_docx, soffice_available


class PdfError(RuntimeError):
    pass


def _open(path: str | Path):
    from pypdf import PdfReader

    return PdfReader(str(path))


def _require_pdf(path: str | Path) -> Path:
    p = Path(path)
    if not p.is_file():
        raise PdfError(f"Файл не найден: {p}")
    if p.suffix.lower() != ".pdf":
        raise PdfError(f"Ожидается .pdf, получен: {p.suffix or '(без расширения)'}")
    return p


def parse_pages_spec(spec: str | None, total_pages: int) -> list[int]:
    """Parse '1-3,5', 'all', 'even', 'odd' into 1-based page numbers."""
    spec = (spec or "all").strip().lower()
    if spec in ("", "all"):
        return list(range(1, total_pages + 1))
    if spec == "even":
        return [p for p in range(1, total_pages + 1) if p % 2 == 0]
    if spec == "odd":
        return [p for p in range(1, total_pages + 1) if p % 2 == 1]
    pages: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            try:
                a, b = part.split("-", 1)
                start, end = int(a), int(b)
                if start > end:
                    start, end = end, start
                pages.update(range(start, end + 1))
            except ValueError as exc:
                raise PdfError(f"Некорректный диапазон страниц: {part}") from exc
        else:
            try:
                pages.add(int(part))
            except ValueError as exc:
                raise PdfError(f"Некорректный номер страницы: {part}") from exc
    result = [p for p in sorted(pages) if 1 <= p <= total_pages]
    if not result:
        raise PdfError(f"Нет допустимых страниц в диапазоне: {spec} (всего страниц: {total_pages})")
    return result


def _save(writer, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        from vortexcode.security import backup_before_overwrite

        backup_before_overwrite(target)
    with open(target, "wb") as fh:
        writer.write(fh)
    if not target.is_file() or target.stat().st_size <= 0:
        raise PdfError(f"Не удалось записать PDF: {target}")
    return (
        f"✅ PDF сохранён: {target} | {target.stat().st_size} байт | "
        f"страниц: {len(writer.pages)}"
    )


def pdf_info(path: str | Path) -> str:
    src = _require_pdf(path)
    try:
        reader = _open(src)
    except Exception as exc:
        return f"❌ Не удалось открыть PDF `{src}`: {exc}"
    meta = reader.metadata or {}
    lines = [
        f"📄 PDF: {src.name}",
        f"  Страниц: {len(reader.pages)}",
        f"  Зашифрован: {'да' if reader.is_encrypted else 'нет'}",
    ]
    if meta.get("/Title"):
        lines.append(f"  Заголовок: {meta['/Title']}")
    if meta.get("/Author"):
        lines.append(f"  Автор: {meta['/Author']}")
    if meta.get("/Producer"):
        lines.append(f"  Генератор: {meta['/Producer']}")
    for idx, page in enumerate(reader.pages[:50], start=1):
        box = page.mediabox
        if box:
            w = float(box.width) / 72 * 25.4
            h = float(box.height) / 72 * 25.4
            lines.append(f"  Стр. {idx}: {w:.0f}×{h:.0f} мм")
    if len(reader.pages) > 50:
        lines.append("  … (показаны размеры первых 50 страниц)")
    return "\n".join(lines)


def pdf_merge(out: str | Path, *inputs: str | Path) -> str:
    if len(inputs) < 2:
        raise PdfError("Usage: pdf_merge <out.pdf> <file1.pdf> <file2.pdf> ...")
    from pypdf import PdfWriter

    writer = PdfWriter()
    names: list[str] = []
    for raw in inputs:
        src = _require_pdf(raw)
        try:
            reader = _open(src)
            for page in reader.pages:
                writer.add_page(page)
            names.append(src.name)
        except Exception as exc:
            raise PdfError(f"Не удалось прочитать `{src}`: {exc}") from exc
    target = Path(out)
    if target.suffix.lower() != ".pdf":
        target = target.with_suffix(".pdf")
    result = _save(writer, target)
    return result + f"\n  Объединено: {', '.join(names)}"


def pdf_split(path: str | Path, out_dir: str | Path | None = None) -> str:
    src = _require_pdf(path)
    reader = _open(src)
    total = len(reader.pages)
    if total <= 1:
        return f"ℹ️ В `{src.name}` только одна страница — разделение не требуется."
    base = Path(out_dir) if out_dir else src.parent / f"{src.stem}_pages"
    base.mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_page(page)
        target = base / f"{src.stem}_p{idx:03d}.pdf"
        _save(writer, target)
        saved.append(target.name)
    return f"✅ PDF разделён на {total} файлов: {base}\n  " + ", ".join(saved[:20]) + (
        "…" if total > 20 else ""
    )


def pdf_extract(path: str | Path, pages_spec: str | None = None, out: str | Path | None = None) -> str:
    src = _require_pdf(path)
    reader = _open(src)
    pages = parse_pages_spec(pages_spec, len(reader.pages))
    from pypdf import PdfWriter

    writer = PdfWriter()
    for number in pages:
        writer.add_page(reader.pages[number - 1])
    target = Path(out) if out else src.parent / f"{src.stem}_extracted.pdf"
    if target.suffix.lower() != ".pdf":
        target = target.with_suffix(".pdf")
    return _save(writer, target) + f"\n  Страницы: {', '.join(map(str, pages))}"


def pdf_remove_pages(path: str | Path, pages_spec: str, out: str | Path | None = None) -> str:
    src = _require_pdf(path)
    reader = _open(src)
    total = len(reader.pages)
    to_remove = set(parse_pages_spec(pages_spec, total))
    from pypdf import PdfWriter

    writer = PdfWriter()
    kept: list[int] = []
    for number in range(1, total + 1):
        if number in to_remove:
            continue
        writer.add_page(reader.pages[number - 1])
        kept.append(number)
    if not kept:
        raise PdfError("Нельзя удалить все страницы документа.")
    target = Path(out) if out else src.parent / f"{src.stem}_removed.pdf"
    if target.suffix.lower() != ".pdf":
        target = target.with_suffix(".pdf")
    return _save(writer, target) + f"\n  Оставшиеся страницы: {', '.join(map(str, kept))}"


def pdf_rotate(
    path: str | Path,
    angle: int,
    pages_spec: str | None = None,
    out: str | Path | None = None,
) -> str:
    if angle % 90 != 0:
        raise PdfError("Угол поворота должен быть кратен 90 (90, 180, 270).")
    src = _require_pdf(path)
    reader = _open(src)
    pages = parse_pages_spec(pages_spec, len(reader.pages))
    from pypdf import PdfWriter

    writer = PdfWriter()
    for number in range(1, len(reader.pages) + 1):
        page = reader.pages[number - 1]
        if number in pages:
            page.rotate(angle)
        writer.add_page(page)
    target = Path(out) if out else src.parent / f"{src.stem}_rot{angle}.pdf"
    if target.suffix.lower() != ".pdf":
        target = target.with_suffix(".pdf")
    return _save(writer, target) + f"\n  Повёрнуто на {angle}°: страницы {', '.join(map(str, pages))}"


def _table_heuristic(text: str) -> str:
    """Best-effort table detection: rows where columns align on 2+ spaces."""
    out: list[str] = []
    for line in text.splitlines():
        cells = re.split(r"\s{2,}", line.strip())
        if len(cells) >= 2:
            out.append(" | ".join(cell.strip() for cell in cells if cell.strip()))
        else:
            out.append(line)
    return "\n".join(out)


def pdf_extract_text(
    path: str | Path,
    pages_spec: str | None = None,
    max_pages: int = 200,
    with_tables: bool = False,
) -> str:
    src = _require_pdf(path)
    reader = _open(src)
    total = len(reader.pages)
    pages = parse_pages_spec(pages_spec or "all", total)[:max_pages]
    chunks: list[str] = []
    for number in pages:
        try:
            text = reader.pages[number - 1].extract_text() or ""
        except Exception as exc:
            chunks.append(f"[Стр. {number}: ошибка извлечения — {exc}]")
            continue
        if with_tables:
            text = _table_heuristic(text)
        chunks.append(f"===== Страница {number} =====\n{text.strip()}")
    if not chunks:
        return "ℹ️ Из документа не извлечён текст (возможно, это скан без текстового слоя)."
    return "\n\n".join(chunks)


def pdf_annotate(
    path: str | Path,
    page: int,
    text: str,
    out: str | Path | None = None,
) -> str:
    src = _require_pdf(path)
    reader = _open(src)
    total = len(reader.pages)
    if not (1 <= page <= total):
        raise PdfError(f"Страница {page} вне диапазона 1..{total}")
    try:
        from pypdf import PdfWriter
        from pypdf.annotations import FreeText
        from pypdf.generic import RectangleObject

        annotation = FreeText(
            text=text[:500],
            rect=RectangleObject([60, 520, 460, 560]),
        )
        writer = PdfWriter()
        writer.append(reader)
        writer.add_annotation(page_number=page - 1, annotation=annotation)
    except Exception as exc:
        raise PdfError(f"Аннотация не поддерживается этой версией pypdf: {exc}") from exc
    target = Path(out) if out else src.parent / f"{src.stem}_annotated.pdf"
    if target.suffix.lower() != ".pdf":
        target = target.with_suffix(".pdf")
    return _save(writer, target) + f"\n  Комментарий добавлен на страницу {page}"


def make_pdf(out: str | Path, markdown_text: str) -> str:
    """Create a PDF from Markdown: build DOCX via python-docx, then convert with LibreOffice."""
    target = Path(out)
    if target.suffix.lower() != ".pdf":
        target = target.with_suffix(".pdf")
    if not soffice_available():
        return (
            "❌ LibreOffice не установлен — создание PDF недоступно. "
            "Установите LibreOffice (`sudo apt install libreoffice`) или "
            "создайте `.docx` через `make_docx`."
        )
    from vortexcode.docs.md_docx import markdown_to_docx

    with tempfile.TemporaryDirectory(prefix="vortex_pdf_") as tmp:
        tmp_path = Path(tmp)
        docx_path = tmp_path / f"{target.stem}.docx"
        lines = markdown_text.splitlines()
        try:
            paragraphs, tables = markdown_to_docx(lines, docx_path)
        except Exception as exc:
            return f"❌ Не удалось собрать промежуточный DOCX: {exc}"
        result = _docx_to_pdf_inline(docx_path, target)
        if not result.startswith("✅"):
            return result
    return (
        f"{result}\n  Абзацев: {paragraphs} | Таблиц: {tables}"
    )


def _docx_to_pdf_inline(src: Path, target: Path) -> str:
    import shutil

    from vortexcode.docs.convert import _run_soffice_convert

    with tempfile.TemporaryDirectory(prefix="vortex_pdf2_") as tmp:
        out_dir = Path(tmp)
        try:
            produced = _run_soffice_convert(src, "pdf", out_dir)
        except RuntimeError as exc:
            return f"❌ {exc}"
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            from vortexcode.security import backup_before_overwrite

            backup_before_overwrite(target)
        shutil.copy2(str(produced), str(target))
        if not target.is_file() or target.stat().st_size <= 0:
            return f"❌ PDF не создан: {target}"
    return f"✅ PDF создан: {target} | {target.stat().st_size} байт"


__all__ = [
    "PdfError",
    "docx_to_pdf",
    "make_pdf",
    "parse_pages_spec",
    "pdf_annotate",
    "pdf_extract",
    "pdf_extract_text",
    "pdf_info",
    "pdf_merge",
    "pdf_remove_pages",
    "pdf_rotate",
    "pdf_split",
    "pdf_to_docx",
]
