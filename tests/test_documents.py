"""Tests for document extraction and attachment intake (PDF/Office/ODF/Adobe/text)."""

from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.attachments.extractors import (
    ADOBE_BINARY_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    extract_document_text,
)
from vortexcode.attachments.manager import AttachmentManager
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv


class TestDocumentExtractors(unittest.TestCase):
    def test_markdown_and_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notes.md"
            path.write_text("# Title\n\nHello Markdown", encoding="utf-8")
            result = extract_document_text(path)
        self.assertTrue(result.ok)
        self.assertIn("Hello Markdown", result.text)
        self.assertEqual(result.extractor, "text")

    def test_rtf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "doc.rtf"
            path.write_text(r"{\rtf1\ansi Hello\par World}", encoding="utf-8")
            result = extract_document_text(path)
        self.assertTrue(result.ok)
        self.assertIn("Hello", result.text)
        self.assertIn("World", result.text)

    def test_docx(self) -> None:
        from docx import Document

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.docx"
            document = Document()
            document.add_heading("Air Astana Q2 2025", level=1)
            document.add_paragraph("Revenue USD 365.8 million")
            table = document.add_table(rows=2, cols=2)
            table.rows[0].cells[0].text = "Metric"
            table.rows[0].cells[1].text = "Value"
            table.rows[1].cells[0].text = "Revenue"
            table.rows[1].cells[1].text = "365.8"
            document.save(str(path))
            result = extract_document_text(path)
        self.assertTrue(result.ok)
        self.assertIn("Air Astana", result.text)
        self.assertIn("365.8", result.text)

    def test_xlsx(self) -> None:
        import openpyxl

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.xlsx"
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.append(["Metric", "Value"])
            sheet.append(["Revenue", 365.8])
            workbook.save(str(path))
            result = extract_document_text(path)
        self.assertTrue(result.ok)
        self.assertIn("Revenue", result.text)
        self.assertIn("365.8", result.text)

    def test_odt(self) -> None:
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<office:document-content '
            'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
            "<office:body><office:text>"
            "<text:h>Air Astana</text:h>"
            "<text:p>Q2 2025 report</text:p>"
            "</office:text></office:body></office:document-content>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.odt"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("content.xml", content)
            result = extract_document_text(path)
        self.assertTrue(result.ok)
        self.assertIn("Air Astana", result.text)
        self.assertIn("Q2 2025", result.text)

    def test_adobe_binary_is_guarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "design.psd"
            path.write_bytes(b"8BPS\x00\x01" + b"\x00" * 32)
            result = extract_document_text(path)
        self.assertFalse(result.ok)
        self.assertIn("Adobe", result.metadata.get("note", ""))
        self.assertIn(".psd", ADOBE_BINARY_EXTENSIONS)
        self.assertIn(".md", DOCUMENT_EXTENSIONS)


class TestDocumentAttachments(unittest.TestCase):
    def test_docx_attachment_extracts_text(self) -> None:
        from docx import Document

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.docx"
            document = Document()
            document.add_heading("Air Astana", level=1)
            document.add_paragraph("Q2 2025 passengers: 2.5 million")
            document.save(str(path))
            manager = AttachmentManager(workspace_dir=Path(tmp))
            record = manager.attach_path(path)
        self.assertEqual(record.kind, "document")
        self.assertIn("Air Astana", record.preview)
        self.assertEqual(record.metadata.get("extractor"), "python-docx")

    def test_read_document_command(self) -> None:
        from docx import Document

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            path = workspace / "report.docx"
            document = Document()
            document.add_paragraph("Hello from DOCX")
            document.save(str(path))
            env = VortexEnv(EnvironmentConfig(workspace_dir=workspace))
            env.start()
            try:
                out = env.communicate(f'read_document "{path}"')
            finally:
                env.close()
        self.assertIn("Hello from DOCX", out)
        self.assertIn("extractor=python-docx", out)



class TestMakeXlsxTool(unittest.TestCase):
    def test_make_xlsx_creates_real_workbook(self) -> None:
        import openpyxl

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.xlsx"
            markdown = (
                "## Summary\n"
                "| Metric | Value |\n"
                "|---|---|\n"
                "| Passengers | 3.3M |\n\n"
                "## Sources\n"
                "| Source | URL |\n"
                "|---|---|\n"
                "| KazStat | https://stat.gov.kz |\n"
            )
            env = VortexEnv(EnvironmentConfig(workspace_dir=Path(tmp)))
            env.start()
            try:
                out = env.communicate(
                    f'make_xlsx "{target}"\n{markdown}\nend_of_xlsx'
                )
            finally:
                env.close()
            self.assertIn("✅ XLSX создан", out)
            self.assertTrue(target.is_file())
            workbook = openpyxl.load_workbook(str(target), read_only=True, data_only=True)
            self.assertEqual(workbook.sheetnames, ["Summary", "Sources"])
            self.assertGreaterEqual(workbook["Summary"].max_row, 2)
            self.assertGreaterEqual(workbook["Sources"].max_row, 2)


if __name__ == "__main__":
    unittest.main()
