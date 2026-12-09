"""Text extraction for document attachments.

Supports PDF, Microsoft Office, LibreOffice/ODF, Adobe binary formats and plain
text/Markdown. Extraction is best-effort and never executes macros or embedded
code. External converters (pdftotext, LibreOffice) are used when available;
otherwise pure-Python fallbacks are tried.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".mdx",
    ".rst",
    ".log",
    ".ini",
    ".cfg",
    ".conf",
    ".json",
    ".yaml",
    ".yml",
    ".csv",
    ".tsv",
    ".xml",
    ".html",
    ".htm",
    ".tex",
    ".rtf",
    ".srt",
    ".vtt",
}
PDF_EXTENSIONS = {".pdf"}
DOCX_EXTENSIONS = {".docx", ".docm"}
XLSX_EXTENSIONS = {".xlsx", ".xlsm"}
PPTX_EXTENSIONS = {".pptx", ".pptm"}
ODF_EXTENSIONS = {".odt", ".ods", ".odp", ".odg"}
LEGACY_OFFICE_EXTENSIONS = {".doc", ".xls", ".ppt"}
ADOBE_BINARY_EXTENSIONS = {".psd", ".ai", ".indd", ".indb", ".xd"}
DOCUMENT_EXTENSIONS = (
    TEXT_EXTENSIONS
    | PDF_EXTENSIONS
    | DOCX_EXTENSIONS
    | XLSX_EXTENSIONS
    | PPTX_EXTENSIONS
    | ODF_EXTENSIONS
    | LEGACY_OFFICE_EXTENSIONS
    | ADOBE_BINARY_EXTENSIONS
)


@dataclass
class ExtractionResult:
    text: str
    extractor: str
    metadata: dict[str, Any] = field(default_factory=dict)
    ok: bool = True

    def truncated(self, limit: int) -> ExtractionResult:
        text = self.text or ""
        if len(text) <= limit:
            return self
        self.metadata["truncated"] = True
        self.metadata["total_chars"] = len(text)
        self.text = text[:limit]
        return self


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_rtf(text: str) -> str:
    text = re.sub(r"\\'([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)
    text = text.replace("\\par", "\n").replace("\\line", "\n").replace("\\tab", "\t")
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", text)
    text = text.replace("{", "").replace("}", "")
    return text


def _pdf_text(path: Path, max_pages: int) -> ExtractionResult:
    executable = shutil.which("pdftotext")
    if executable:
        try:
            result = subprocess.run(
                [
                    executable,
                    "-layout",
                    "-f",
                    "1",
                    "-l",
                    str(max_pages),
                    str(path),
                    "-",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if result.returncode == 0 and (result.stdout or "").strip():
                return ExtractionResult(
                    result.stdout,
                    "pdftotext",
                    {"pages": max_pages, "chars": len(result.stdout)},
                )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        from pypdf import PdfReader
    except Exception:  # noqa: BLE001
        return ExtractionResult(
            "",
            "pdf",
            {"error": "pdftotext/pypdf недоступны"},
            False,
        )
    try:
        reader = PdfReader(str(path))
        pages = []
        for page in reader.pages[:max_pages]:
            pages.append(page.extract_text() or "")
        text = "\n\n".join(pages)
        return ExtractionResult(
            text,
            "pypdf",
            {"pages": min(len(reader.pages), max_pages), "chars": len(text)},
        )
    except Exception as exc:  # noqa: BLE001
        return ExtractionResult("", "pdf", {"error": str(exc)}, False)


def _docx_text(path: Path) -> ExtractionResult:
    try:
        from docx import Document
    except Exception:  # noqa: BLE001
        return ExtractionResult(
            "", "docx", {"error": "python-docx не установлен"}, False
        )
    try:
        document = Document(str(path))
    except Exception as exc:  # noqa: BLE001
        return ExtractionResult("", "docx", {"error": str(exc)}, False)
    parts: list[str] = []
    for paragraph in document.paragraphs:
        if paragraph.text.strip():
            parts.append(paragraph.text)
    for table in document.tables:
        for row in table.rows:
            values = [cell.text.strip() for cell in row.cells]
            if any(values):
                parts.append(" | ".join(values))
    text = "\n".join(parts)
    return ExtractionResult(
        text,
        "python-docx",
        {"paragraphs": len(document.paragraphs), "tables": len(document.tables)},
    )


def _xlsx_text_xml(path: Path) -> ExtractionResult:
    shared: list[str] = []
    parts: list[str] = []
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                for item in root.iter():
                    if _tag(item) == "si":
                        shared.append(
                            "".join(
                                child.text or ""
                                for child in item.iter()
                                if _tag(child) == "t"
                            )
                        )
            sheets = sorted(
                name
                for name in names
                if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
            )
            for sheet in sheets[:10]:
                root = ET.fromstring(archive.read(sheet))
                for row in root.iter():
                    if _tag(row) != "row":
                        continue
                    cells: list[str] = []
                    for cell in row:
                        if _tag(cell) != "c":
                            continue
                        cell_type = cell.get("t")
                        value = next(
                            (child for child in cell if _tag(child) == "v"), None
                        )
                        if cell_type == "s" and value is not None and value.text:
                            try:
                                cells.append(shared[int(value.text)])
                            except (ValueError, IndexError):
                                cells.append("")
                        elif cell_type == "inlineStr":
                            cells.append(
                                "".join(
                                    child.text or ""
                                    for child in cell.iter()
                                    if _tag(child) == "t"
                                )
                            )
                        elif value is not None:
                            cells.append(value.text or "")
                    if any(cells):
                        parts.append(" | ".join(cells))
    except Exception as exc:  # noqa: BLE001
        return ExtractionResult("", "xlsx-xml", {"error": str(exc)}, False)
    text = "\n".join(parts)
    return ExtractionResult(text, "xlsx-xml", {"sheets": len(sheets)})


def _xlsx_text(path: Path) -> ExtractionResult:
    try:
        import openpyxl
    except Exception:  # noqa: BLE001
        return _xlsx_text_xml(path)
    try:
        workbook = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        return ExtractionResult("", "openpyxl", {"error": str(exc)}, False)
    parts: list[str] = []
    for sheet in workbook.worksheets[:10]:
        parts.append(f"## Sheet: {sheet.title}")
        for row_index, row in enumerate(sheet.iter_rows(values_only=True)):
            if row_index >= 300:
                parts.append("... (truncated sheet)")
                break
            values = [str(value) for value in row if value is not None]
            if values:
                parts.append(" | ".join(values))
    text = "\n".join(parts)
    return ExtractionResult(
        text, "openpyxl", {"sheets": len(workbook.worksheets)}
    )


def _pptx_text(path: Path, max_pages: int) -> ExtractionResult:
    parts: list[str] = []
    try:
        with zipfile.ZipFile(path) as archive:
            slides = sorted(
                (
                    name
                    for name in archive.namelist()
                    if re.match(r"ppt/slides/slide\d+\.xml$", name)
                ),
                key=lambda name: int(re.search(r"(\d+)", name).group(1)),
            )
            for index, slide in enumerate(slides[:max_pages], 1):
                root = ET.fromstring(archive.read(slide))
                texts = [
                    element.text
                    for element in root.iter()
                    if _tag(element) == "t" and element.text
                ]
                parts.append(f"## Slide {index}\n" + "\n".join(texts))
    except Exception as exc:  # noqa: BLE001
        return ExtractionResult("", "pptx", {"error": str(exc)}, False)
    text = "\n\n".join(parts)
    return ExtractionResult(text, "pptx", {"slides": len(slides)})


def _odf_text(path: Path) -> ExtractionResult:
    try:
        with zipfile.ZipFile(path) as archive:
            root = ET.fromstring(archive.read("content.xml"))
    except Exception as exc:  # noqa: BLE001
        return ExtractionResult("", "odf", {"error": str(exc)}, False)
    suffix = path.suffix.lower()
    parts: list[str] = []
    if suffix == ".ods":
        for row in root.iter():
            if _tag(row) != "table-row":
                continue
            cells = [
                "".join(cell.itertext()).strip()
                for cell in row
                if _tag(cell) == "table-cell"
            ]
            if any(cells):
                parts.append(" | ".join(cells))
    elif suffix == ".odp":
        for page in root.iter():
            if _tag(page) in ("page", "slide"):
                text = "".join(page.itertext()).strip()
                if text:
                    parts.append(text)
    else:
        for element in root.iter():
            if _tag(element) in ("p", "h"):
                text = "".join(element.itertext()).strip()
                if text:
                    parts.append(text)
    text = "\n".join(parts)
    return ExtractionResult(text, "odf", {"format": suffix})


def _legacy_office_text(path: Path) -> ExtractionResult:
    executable = shutil.which("soffice") or shutil.which("libreoffice")
    if not executable:
        return ExtractionResult(
            "",
            "legacy-office",
            {"error": "LibreOffice/soffice не установлен"},
            False,
        )
    target = {".doc": "txt:Text", ".xls": "csv", ".ppt": "txt:Text"}.get(
        path.suffix.lower(), "txt:Text"
    )
    expected = {"txt:Text": ".txt", "csv": ".csv"}.get(target, ".txt")
    try:
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp) / "profile"
            profile.mkdir()
            subprocess.run(
                [
                    executable,
                    "--headless",
                    f"-env:UserInstallation=file://{profile}",
                    "--convert-to",
                    target,
                    "--outdir",
                    temp,
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=40,
                check=False,
            )
            converted = Path(temp) / (path.stem + expected)
            if converted.exists():
                text = converted.read_text(encoding="utf-8", errors="replace")
                return ExtractionResult(
                    text, "libreoffice", {"converted": converted.suffix}
                )
    except (OSError, subprocess.SubprocessError) as exc:
        return ExtractionResult("", "legacy-office", {"error": str(exc)}, False)
    return ExtractionResult(
        "", "legacy-office", {"error": "конвертация LibreOffice не удалась"}, False
    )


def extract_document_text(
    path: Path,
    *,
    max_chars: int = 20000,
    max_pages: int = 20,
) -> ExtractionResult:
    """Extract text from a document; never raises."""

    suffix = path.suffix.lower()
    try:
        if suffix in TEXT_EXTENSIONS:
            text = _read_text(path)
            if suffix == ".rtf":
                text = _strip_rtf(text)
            return ExtractionResult(text, "text", {"format": suffix}).truncated(
                max_chars
            )
        if suffix in PDF_EXTENSIONS:
            return _pdf_text(path, max_pages).truncated(max_chars)
        if suffix in DOCX_EXTENSIONS:
            return _docx_text(path).truncated(max_chars)
        if suffix in XLSX_EXTENSIONS:
            return _xlsx_text(path).truncated(max_chars)
        if suffix in PPTX_EXTENSIONS:
            return _pptx_text(path, max_pages).truncated(max_chars)
        if suffix in ODF_EXTENSIONS:
            return _odf_text(path).truncated(max_chars)
        if suffix in LEGACY_OFFICE_EXTENSIONS:
            return _legacy_office_text(path).truncated(max_chars)
        if suffix in ADOBE_BINARY_EXTENSIONS:
            return ExtractionResult(
                "",
                "adobe-binary",
                {
                    "note": "Adobe binary format: text extraction unavailable; metadata/strings only",
                    "format": suffix,
                },
                False,
            )
    except Exception as exc:  # noqa: BLE001
        return ExtractionResult("", "document", {"error": str(exc)}, False)
    return ExtractionResult("", "document", {"note": "unsupported format"}, False)
