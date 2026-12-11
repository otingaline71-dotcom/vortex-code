"""Regression tests for the Bitcoin Q1 incident fixes (edit loop + DOCS output)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.agent.agents import DefaultAgentConfig
from vortexcode.agent.mode_prompts import apply_mode_overrides
from vortexcode.agent.output_check import verify_docs_submission, verify_output
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv

_BAD_EDIT = "edit 1:1\ny = 2\n  z = 3\nend_of_edit"


class TestEditSyntaxLoopGuard(unittest.TestCase):
    def test_two_syntax_errors_force_full_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "demo.py"
            target.write_text("x = 1\n", encoding="utf-8")
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                env.communicate(f'open "{target}"')
                first = env.communicate(_BAD_EDIT)
                second = env.communicate(_BAD_EDIT)
                self.assertIn("SyntaxError", first)
                self.assertIn("ЗАБЛОКИРОВАНЫ", second)

                blocked = env.communicate(_BAD_EDIT)
                self.assertIn("заблокированы", blocked)
                self.assertIn("write_file", blocked)

                rewrite = env.communicate(
                    f'write_file "{target}"\nx = 42\nend_of_file'
                )
                self.assertIn("✅", rewrite)
                self.assertEqual(target.read_text(encoding="utf-8").strip(), "x = 42")
                self.assertNotIn(str(target.resolve()), env._force_full_rewrite)

                edit_again = env.communicate("edit 1:1\ny = 7\nend_of_edit")
                self.assertIn("✅", edit_again)
                self.assertIn("y = 7", target.read_text(encoding="utf-8"))
            finally:
                env.close()

    def test_force_full_rewrite_blocks_insert_and_str_replace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "demo.py"
            target.write_text("x = 1\n", encoding="utf-8")
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                env.communicate(f'open "{target}"')
                env.communicate(_BAD_EDIT)
                env.communicate(_BAD_EDIT)
                insert = env.communicate("insert 1\ny = 2\nend_of_insert")
                self.assertIn("заблокированы", insert)
                replace = env.communicate(
                    f'str_replace_editor str_replace "{target}" "x = 1" "x = 2"'
                )
                self.assertIn("заблокированы", replace)
            finally:
                env.close()


class TestWriteFileLoopGuard(unittest.TestCase):
    def test_three_syntax_failures_stop_full_rewrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "demo.py"
            target.write_text("x = 1\n", encoding="utf-8")
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                bad = (
                    f'write_file "{target}"\n'
                    "def broken(:\n"
                    "  pass\n"
                    "end_of_file"
                )
                for _ in range(3):
                    out = env.communicate(bad)
                    self.assertIn("ОШИБКУ", out)
                blocked = env.communicate(bad)
                self.assertIn("СТОП ЦИКЛА WRITE_FILE", blocked)
                self.assertEqual(target.read_text(encoding="utf-8").strip(), "x = 1")
            finally:
                env.close()

    def test_corrected_rewrite_recovers_after_three_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "demo.py"
            target.write_text("x = 1\n", encoding="utf-8")
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                bad = (
                    f'write_file "{target}"\n'
                    "def broken(:\n"
                    "  pass\n"
                    "end_of_file"
                )
                for _ in range(3):
                    env.communicate(bad)
                # A different, valid body must NOT be bricked by the loop guard.
                good = (
                    f'write_file "{target}"\n'
                    "def ok():\n"
                    "    return 42\n"
                    "end_of_file"
                )
                out = env.communicate(good)
                self.assertNotIn("СТОП ЦИКЛА WRITE_FILE", out)
                self.assertIn("✅", out)
                self.assertIn("def ok", target.read_text(encoding="utf-8"))
            finally:
                env.close()

    def test_complete_rewrite_skips_auto_inheritance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "full.py"
            target.write_text("def old():\n    return 1\n", encoding="utf-8")
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                lines = ["def main():", "    return 0", ""]
                lines += [f"VALUE_{index} = {index}" for index in range(110)]
                lines += [
                    "",
                    'if __name__ == "__main__":',
                    "    raise SystemExit(main())",
                ]
                code = "\n".join(lines)
                with mock.patch.object(env.inheritance, "inherit_and_repair") as inherit:
                    out = env.communicate(
                        f'write_file "{target}"\n{code}\nend_of_file'
                    )
                self.assertIn("✅", out)
                inherit.assert_not_called()
            finally:
                env.close()


class TestMakeDocxTool(unittest.TestCase):
    def test_make_docx_from_markdown_without_python_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.docx"
            markdown = (
                "# Air Astana Q2 2025\n\n"
                "## Метрики\n\n"
                "- Выручка: USD 365.8 млн\n"
                "- EBITDAR: USD 97.1 млн\n\n"
                "| Метрика | Значение |\n"
                "|---|---|\n"
                "| Выручка | 365.8 |\n"
                "| EBITDAR | 97.1 |\n"
            )
            env = VortexEnv(EnvironmentConfig(workspace_dir=Path(tmp)))
            env.start()
            try:
                out = env.communicate(
                    f'make_docx "{target}"\n{markdown}\nend_of_docx'
                )
            finally:
                env.close()
            self.assertIn("✅ DOCX создан", out)
            self.assertTrue(target.is_file())
            self.assertGreater(target.stat().st_size, 0)
            from docx import Document

            document = Document(str(target))
            self.assertGreaterEqual(len(document.tables), 1)
            self.assertTrue(
                any("Air Astana" in paragraph.text for paragraph in document.paragraphs)
            )


class TestDocsOutputVerification(unittest.TestCase):
    def test_existing_report_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            report = ws / "report.txt"
            report.write_text("start\npeak\nmin\nend\nchange\n", encoding="utf-8")
            ok, checks, summary = verify_docs_submission(
                f"Отчёт готов: {report} | проверено", ws
            )
            self.assertTrue(ok)
            self.assertTrue(any(check.ok for check in checks))
            self.assertIn("проверка: OK", summary)
            self.assertIn(str(report), summary)

    def test_relative_basename_resolves_in_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "bitcoin_q1_2025_report.txt").write_text("a\nb\n", encoding="utf-8")
            ok, _, _ = verify_docs_submission(
                "submit bitcoin_q1_2025_report.txt", ws
            )
            self.assertTrue(ok)

    def test_missing_or_unspecified_report_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            missing, _, message = verify_docs_submission(
                "submit /tmp/does-not-exist-report.txt", ws
            )
            self.assertFalse(missing)
            self.assertIn("не создан", message)
            none, _, message2 = verify_docs_submission("submit всё готово", ws)
            self.assertFalse(none)
            self.assertTrue("make_docx" in message2 or "не указан путь" in message2 or "не создан" in message2)

    def test_verify_output_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            report = ws / "report.txt"
            report.write_text("a\nb\nc\n", encoding="utf-8")
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                out = env.communicate(f'verify_output "{report}"')
            finally:
                env.close()
            self.assertIn("размер: 6 байт", out)
            self.assertIn("строк: 3", out)
            self.assertIn("проверка: OK", out)

    def test_verify_output_flags_empty_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.txt"
            empty.write_text("", encoding="utf-8")
            check = verify_output(empty)
            self.assertFalse(check.ok)
            self.assertIn("пуст", check.message)


class TestDocsModePrompt(unittest.TestCase):
    def test_docs_rules_appended(self) -> None:
        cfg = DefaultAgentConfig()
        cfg.templates.system_template = "BASE"
        apply_mode_overrides(cfg, "docs")
        self.assertEqual(cfg.mode, "docs")
        self.assertIn("РЕЖИМ DOCS", cfg.templates.system_template)
        self.assertIn("verify_output", cfg.templates.system_template)
        self.assertIn("401/403/429", cfg.templates.system_template)

    def test_math_lean_rules_appended(self) -> None:
        cfg = DefaultAgentConfig()
        cfg.templates.system_template = "BASE"
        apply_mode_overrides(cfg, "math-lean")
        self.assertEqual(cfg.mode, "math-lean")
        self.assertIn("РЕЖИМ MATH-LEAN", cfg.templates.system_template)


if __name__ == "__main__":
    unittest.main()
