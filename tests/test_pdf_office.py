"""Tests for PDF operations, Office conversion, PPTX and CSV builders."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.docs.convert import soffice_available
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
from vortexcode.pdf import (
    PdfError,
    pdf_annotate,
    pdf_extract,
    pdf_info,
    pdf_merge,
    pdf_remove_pages,
    pdf_rotate,
    pdf_split,
)


def make_blank_pdf(path: Path, pages: int = 2) -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=300)
    with open(path, "wb") as fh:
        writer.write(fh)


class TestPdfStructureOps(unittest.TestCase):
    def test_info_merge_split(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a = base / "a.pdf"
            b = base / "b.pdf"
            make_blank_pdf(a, pages=2)
            make_blank_pdf(b, pages=1)
            info = pdf_info(a)
            self.assertIn("Страниц: 2", info)
            merged = base / "merged.pdf"
            out = pdf_merge(merged, a, b)
            self.assertTrue(merged.is_file())
            self.assertIn("страниц: 3", out)
            out_split = pdf_split(merged, base / "parts")
            self.assertIn("разделён на 3", out_split)
            self.assertEqual(len(list((base / "parts").glob("*.pdf"))), 3)

    def test_extract_remove_rotate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.pdf"
            make_blank_pdf(src, pages=4)
            ex = base / "ex.pdf"
            pdf_extract(src, "2-3", ex)
            from pypdf import PdfReader

            self.assertEqual(len(PdfReader(str(ex)).pages), 2)
            rem = base / "rem.pdf"
            pdf_remove_pages(src, "2-3", rem)
            self.assertEqual(len(PdfReader(str(rem)).pages), 2)
            rot = base / "rot.pdf"
            pdf_rotate(src, 90, "1", rot)
            reader = PdfReader(str(rot))
            self.assertEqual(int(reader.pages[0].rotation or 0), 90)

    def test_invalid_spec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "s.pdf"
            make_blank_pdf(src, pages=2)
            with self.assertRaises(PdfError):
                pdf_extract(src, "99")

    def test_annotate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "s.pdf"
            make_blank_pdf(src, pages=1)
            out = pdf_annotate(src, 1, "Заметка")
            self.assertIn("✅", out)


class TestOfficeCommands(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        self.env = VortexEnv(EnvironmentConfig(workspace_dir=self.ws))
        self.env.start()

    def tearDown(self) -> None:
        self.env.close()
        self.tmp.cleanup()

    def communicate(self, action: str) -> str:
        return self.env.communicate(action)

    def test_make_docx(self) -> None:
        out = self.communicate(
            'make_docx "r.docx"\n# Title\n\nText with **bold**\n\n| A | B |\n|---|---|\n| 1 | 2 |\nend_of_docx'
        )
        self.assertIn("✅ DOCX создан", out)
        from docx import Document

        doc = Document(str(self.ws / "r.docx"))
        self.assertEqual(doc.paragraphs[0].text, "Title")
        self.assertEqual(len(doc.tables), 1)

    def test_make_xlsx_formulas_and_charts(self) -> None:
        out = self.communicate(
            'make_xlsx "r.xlsx"\n## Data\n| Metric | Value |\n|---|---|\n| Revenue | 365.8 |\n| Formula | =B2*2 |\nchart: bar Revenue chart\nend_of_xlsx'
        )
        self.assertIn("✅ XLSX создан", out)
        import openpyxl

        wb = openpyxl.load_workbook(str(self.ws / "r.xlsx"))
        ws = wb["Data"]
        self.assertIsInstance(ws["B2"].value, float)
        self.assertEqual(ws["B3"].value, "=B2*2")
        self.assertGreaterEqual(len(ws._charts), 1)

    def test_make_csv_and_tsv(self) -> None:
        out = self.communicate('make_csv "r.csv"\n| a | b |\n|---|---|\n| 1 | 2 |\nend_of_csv')
        self.assertIn("✅ CSV создан", out)
        content = (self.ws / "r.csv").read_text(encoding="utf-8-sig")
        self.assertIn("a,b", content)
        self.assertIn("1,2", content)
        out_tsv = self.communicate('make_csv "r.tsv" --tsv\n| a | b |\n|---|---|\n| 1 | 2 |\nend_of_csv')
        self.assertIn("✅ CSV создан", out_tsv)
        content_tsv = (self.ws / "r.tsv").read_text(encoding="utf-8-sig")
        self.assertIn("a\tb", content_tsv)

    def test_make_pptx(self) -> None:
        out = self.communicate(
            'make_pptx "r.pptx"\n## Slide One\n- bullet one\n- bullet two\n\n## Slide Two\n| a | b |\n|---|---|\n| 1 | 2 |\nnotes: speaker notes\nend_of_pptx'
        )
        self.assertIn("✅ PPTX создан", out)
        from pptx import Presentation

        prs = Presentation(str(self.ws / "r.pptx"))
        self.assertEqual(len(prs.slides), 2)
        self.assertEqual(prs.slides[0].shapes.title.text, "Slide One")

    @unittest.skipUnless(soffice_available(), "LibreOffice не установлен")
    def test_docx_to_pdf_and_back(self) -> None:
        self.communicate('make_docx "r.docx"\n# Title\n\nHello world paragraph\nend_of_docx')
        out = self.communicate('docx_to_pdf "r.docx"')
        self.assertIn("✅ Конвертировано", out)
        pdf_path = self.ws / "r.pdf"
        self.assertTrue(pdf_path.is_file())
        out_back = self.communicate('pdf_to_docx "r.pdf" "back.docx"')
        self.assertIn("✅ Конвертировано", out_back)
        self.assertTrue((self.ws / "back.docx").is_file())

    @unittest.skipUnless(soffice_available(), "LibreOffice не установлен")
    def test_make_pdf(self) -> None:
        out = self.communicate('make_pdf "r.pdf"\n# PDF Title\n\nSome text here.\nend_of_pdf')
        self.assertIn("✅ PDF создан", out)
        pdf_path = self.ws / "r.pdf"
        self.assertTrue(pdf_path.is_file())
        from pypdf import PdfReader

        reader = PdfReader(str(pdf_path))
        text = reader.pages[0].extract_text() or ""
        self.assertIn("PDF Title", text)

    @unittest.skipUnless(soffice_available(), "LibreOffice не установлен")
    def test_office_convert_legacy_roundtrip(self) -> None:
        self.communicate('make_docx "old.docx"\n# Legacy\n\nText\nend_of_docx')
        out = self.communicate('office_convert "old.docx" "old.odt"')
        self.assertIn("✅ Конвертировано", out)
        self.assertTrue((self.ws / "old.odt").is_file())
        out2 = self.communicate('office_convert "old.odt" "back.docx"')
        self.assertIn("✅ Конвертировано", out2)
        self.assertTrue((self.ws / "back.docx").is_file())

    def test_write_file_rejects_binary_docs(self) -> None:
        out = self.communicate('write_file "x.pdf"\nhello\nend_of_file')
        self.assertIn("❌", out)

    def test_read_document_csv(self) -> None:
        (self.ws / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        out = self.communicate('read_document "data.csv"')
        self.assertIn("1,2", out)


if __name__ == "__main__":
    unittest.main()
