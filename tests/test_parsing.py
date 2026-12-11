"""Tests for tolerant parsing of small-model command formatting."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.tools.parsing import ThoughtActionParser, normalize_malformed_fences


class TestMalformedFences(unittest.TestCase):
    def test_command_on_fence_line(self) -> None:
        raw = '```make_docx "Отчет про змей.docx"\n# Отчёт\nend_of_docx\n```'
        normalized = normalize_malformed_fences(raw)
        self.assertTrue(normalized.startswith("```\nmake_docx"))
        thought, action = ThoughtActionParser()({"message": raw}, [], strict=False)
        self.assertIn("make_docx", action)
        self.assertIn("Отчет про змей.docx", action)

    def test_normal_shell_tag_unchanged(self) -> None:
        raw = "```shell\nls -la\n```"
        self.assertEqual(normalize_malformed_fences(raw), raw)
        _thought, action = ThoughtActionParser()({"message": raw}, [], strict=False)
        self.assertEqual(action.strip(), "ls -la")

    def test_inline_make_xlsx(self) -> None:
        raw = '```make_xlsx "report.xlsx"\n## Sheet\n| a | b |\nend_of_xlsx\n```'
        _thought, action = ThoughtActionParser()({"message": raw}, [], strict=False)
        self.assertTrue(action.startswith("make_xlsx "))

    def test_inner_backticks_do_not_truncate_write_file(self) -> None:
        # A code payload may itself contain triple backticks (e.g. building a
        # markdown fence). Those inline runs must not close the outer fence.
        raw = (
            "```\n"
            'write_file "bot.py"\n'
            'block = f"### {rel}\\n```\\n{body}\\n```\\n"\n'
            "end_of_file\n"
            "```"
        )
        _thought, action = ThoughtActionParser()({"message": raw}, [], strict=False)
        self.assertTrue(action.startswith('write_file "bot.py"'))
        self.assertIn("block = f", action)
        self.assertIn("end_of_file", action)


if __name__ == "__main__":
    unittest.main()
