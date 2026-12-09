"""Tests for TeX-to-Unicode math formatting and Lean 4 check reporting."""

from __future__ import annotations

import shutil
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.equations import format_report, solve_text
from vortexcode.equations.solver import run_lean_check
from vortexcode.formatting import format_math_text


class TestMathFormatter(unittest.TestCase):
    def test_euler_expression(self) -> None:
        source = r"x^2y'' - 3xy' + 4y = 0,\quad x > 0,\ \mathbb{R}"
        result = format_math_text(source)
        self.assertIn("x²y″", result)
        self.assertIn("xy′", result)
        self.assertIn("ℝ", result)
        self.assertNotIn("\\quad", result)
        self.assertNotIn("\\mathbb", result)

    def test_arrows_operators_functions(self) -> None:
        source = (
            r"\leftrightarrow \Leftrightarrow \to \quad \ln x "
            r"\boxed{x^2} \leq \infty \neq \pm \cdot"
        )
        result = format_math_text(source)
        for expected in ("⇔", "→", "ln x", "x²", "≤", "∞", "≠", "±", "·"):
            self.assertIn(expected, result)
        self.assertNotIn("\\leftrightarrow", result)
        self.assertNotIn("\\boxed", result)

    def test_fraction_sqrt_superscript_subscript(self) -> None:
        source = r"\frac{x+1}{x-1} = \sqrt{x^2+1},\ y_1,\ y''"
        result = format_math_text(source)
        self.assertIn("(x+1)/(x-1)", result)
        self.assertIn("√(x²+1)", result)
        self.assertIn("y₁", result)
        self.assertIn("y″", result)

    def test_sets_and_bracket_wrapping(self) -> None:
        source = "[ \\ln x \\leftrightarrow e^x ]\n\\mathbb{Z} \\subset \\mathbb{R}"
        result = format_math_text(source)
        self.assertTrue(result.startswith("ln x ⇔ eˣ"))
        self.assertIn("ℤ", result)
        self.assertIn("⊂", result)

    def test_code_blocks_and_inline_code_preserved(self) -> None:
        source = (
            "Text x^2\n"
            "```lean\n"
            "theorem euler : x^2 * y'' - 3*x*y' + 4*y = 0 := by\n"
            "  sorry\n"
            "```\n"
            "Inline `x^2` stays raw."
        )
        result = format_math_text(source)
        self.assertIn("Text x²", result)
        self.assertIn("x^2 * y'' - 3*x*y'", result)
        self.assertIn("Inline `x^2` stays raw.", result)

    def test_filename_subscript_not_touched(self) -> None:
        self.assertEqual(format_math_text("file_1.py"), "file_1.py")

    def test_currency_not_treated_as_math(self) -> None:
        self.assertEqual(format_math_text("$365.8"), "$365.8")


class TestLeanReporting(unittest.TestCase):
    def test_lean_check_honest_when_unavailable(self) -> None:
        has_lean = shutil.which("lean") is not None or shutil.which("lake") is not None
        check = run_lean_check("example : (1 : Nat) = 1 := by rfl")
        self.assertEqual(check.available, has_lean)
        if not has_lean:
            self.assertIn("не установлены", check.status)

    def test_report_contains_lean_block_and_check(self) -> None:
        results = solve_text("x^2 - 5*x + 6 = 0")
        report = format_report(results, include_lean=True)
        self.assertIn("```lean", report)
        self.assertIn("Проверка Lean:", report)
        self.assertIn("x²", report)
        # Lean code must stay raw inside the fenced block.
        self.assertIn("(3 : ℝ)^2", report)


if __name__ == "__main__":
    unittest.main()
