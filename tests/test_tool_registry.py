"""Tests for the tool registry, prompt visibility and permission profiles."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import yaml

from vortexcode.agent.agents import DefaultAgentConfig
from vortexcode.agent.mode_prompts import apply_mode_overrides
from vortexcode.security import permissions as perm
from vortexcode.security.guardrails import assess_command
from vortexcode.tools.tool_catalog import (
    render_tools_prompt,
    tool_names,
)


class TestToolRegistry(unittest.TestCase):
    def test_required_tools_present(self) -> None:
        names = tool_names()
        required = {
            "make_docx", "make_xlsx", "make_pptx", "make_csv", "make_pdf",
            "pdf_merge", "pdf_split", "office_convert", "read_document",
            "verify_output", "sandbox_test", "write_file", "edit", "open",
        }
        self.assertTrue(required.issubset(names), required - names)

    def test_prompt_renders_tool_names(self) -> None:
        prompt = render_tools_prompt()
        for name in ("make_docx", "make_pptx", "pdf_merge", "office_convert"):
            self.assertIn(name, prompt)
        self.assertIn("Tool Registry", prompt)

    def test_tools_visible_in_every_mode(self) -> None:
        cases = [
            ("hybrid", "default.yaml"),
            ("coder", "coder.yaml"),
            ("docs", "default.yaml"),
            ("math-lean", "default.yaml"),
            ("cybersec", "cybersec_enigma.yaml"),
        ]
        for mode, fname in cases:
            path = REPO_ROOT / "config" / fname
            if not path.exists():
                continue
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            cfg = DefaultAgentConfig.model_validate(raw.get("agent", raw))
            apply_mode_overrides(cfg, mode)
            st = cfg.templates.system_template
            for token in ("make_docx", "make_xlsx", "make_pptx", "make_pdf", "read_document"):
                self.assertIn(token, st, f"{mode}: {token} missing from system prompt")


class TestPermissionProfiles(unittest.TestCase):
    def setUp(self) -> None:
        self._original = perm.get_profile()

    def tearDown(self) -> None:
        perm.set_profile(self._original)

    def test_default_is_normal(self) -> None:
        # Fresh state file may be absent; normal is the conservative default.
        self.assertIn(perm.get_profile(), perm.PROFILES)
        self.assertEqual(perm.DEFAULT_PROFILE, "normal")

    def test_readonly_blocks_mutations_allows_reads(self) -> None:
        perm.set_profile("readonly")
        write = perm.apply_profile('make_docx "x.docx"', assess_command('make_docx "x.docx"', "."))
        self.assertTrue(write.blocked)
        edit = perm.apply_profile('edit 1:2', assess_command("edit 1:2", "."))
        self.assertTrue(edit.blocked)
        read = perm.apply_profile('read_document "x.pdf"', assess_command('read_document "x.pdf"', "."))
        self.assertFalse(read.blocked)

    def test_normal_allows_writes_and_safe_cleanup(self) -> None:
        perm.set_profile("normal")
        write = perm.apply_profile('make_xlsx "x.xlsx"', assess_command('make_xlsx "x.xlsx"', "."))
        self.assertFalse(write.blocked)
        cleanup = perm.apply_profile(
            'rm -rf build', assess_command("rm -rf build", str(REPO_ROOT))
        )
        self.assertFalse(cleanup.blocked)

    def test_strict_confirms_install(self) -> None:
        perm.set_profile("strict")
        dec = perm.apply_profile("pip install requests", assess_command("pip install requests", "."))
        self.assertTrue(dec.requires_confirmation)

    def test_hard_blocks_remain_blocked(self) -> None:
        perm.set_profile("normal")
        dec = assess_command("rm -rf /", str(REPO_ROOT))
        self.assertTrue(dec.blocked)

    def test_profile_persists(self) -> None:
        perm.set_profile("readonly")
        self.assertEqual(perm.get_profile(), "readonly")
        perm.set_profile("normal")
        self.assertEqual(perm.get_profile(), "normal")


class TestDocsAuthoringGuard(unittest.TestCase):
    def test_document_task_routing_heuristic(self) -> None:
        from vortexcode.run.run_shell import _looks_like_document_task

        self.assertTrue(_looks_like_document_task("создай рассказ, таблицу Excel и презентацию PowerPoint"))
        self.assertTrue(_looks_like_document_task("сделай Word-документ на три страницы"))
        self.assertFalse(_looks_like_document_task("исправь ошибки в этом файле"))
        self.assertFalse(_looks_like_document_task("создай новый проект на python"))

    def test_refusal_submit_is_blocked_but_real_file_passes(self) -> None:
        import tempfile

        from vortexcode.agent.output_check import verify_docs_submission

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            ok, _checks, msg = verify_docs_submission(
                "Подготовил рассказ. Инструментов создания файлов нет, поэтому не буду утверждать, что документы созданы.",
                ws,
            )
            self.assertFalse(ok)
            self.assertIn("make_docx", msg)
            real = ws / "report.txt"
            real.write_text("hello", encoding="utf-8")
            ok2, _c2, _m2 = verify_docs_submission(f"Готово: {real} | 5 байт | проверено", ws)
            self.assertTrue(ok2)


if __name__ == "__main__":
    unittest.main()
