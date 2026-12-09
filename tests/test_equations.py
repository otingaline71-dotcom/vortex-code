"""Tests for the .txt equation solver (MATH-LEAN helper)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.equations import (
    format_report,
    format_result,
    solve_file,
    solve_text,
)


def _one(equation: str):
    results = solve_text(equation)
    assert len(results) == 1, results
    return results[0]


class TestSingleEquations(unittest.TestCase):
    def test_linear(self) -> None:
        result = _one("2*x + 3 = 7")
        self.assertEqual(result.status, "solved")
        self.assertEqual([root.text for root in result.roots], ["2"])
        self.assertTrue(any("Проверка" in step for step in result.steps))

    def test_quadratic_rational_roots(self) -> None:
        result = _one("x^2 - 5*x + 6 = 0")
        self.assertEqual(result.status, "solved")
        self.assertEqual(sorted(root.text for root in result.roots), ["2", "3"])

    def test_quadratic_surds(self) -> None:
        result = _one("x^2 - 2 = 0")
        self.assertEqual(result.status, "solved")
        joined = " ".join(root.text for root in result.roots)
        self.assertIn("√2", joined)
        self.assertFalse(any(root.value is not None for root in result.roots))

    def test_quadratic_complex(self) -> None:
        result = _one("x^2 + 1 = 0")
        self.assertEqual(result.status, "solved")
        joined = " ".join(root.text for root in result.roots)
        self.assertIn("i", joined)

    def test_rational_domain(self) -> None:
        result = _one("(x + 1)/(x - 1) = 0")
        self.assertEqual(result.status, "solved")
        self.assertEqual([root.text for root in result.roots], ["-1"])
        self.assertIn("x ≠ 1", " ".join(result.domain))

    def test_identity_and_contradiction(self) -> None:
        identity = _one("2*(x + 1) = 2*x + 2")
        self.assertEqual(identity.status, "identity")
        contradiction = _one("x = x + 1")
        self.assertEqual(contradiction.status, "no_solution")

    def test_cubic_rational_roots(self) -> None:
        result = _one("x^3 - 6*x^2 + 11*x - 6 = 0")
        self.assertEqual(result.status, "solved")
        self.assertEqual(sorted(root.text for root in result.roots), ["1", "2", "3"])

    def test_unsupported_function(self) -> None:
        result = _one("sqrt(x) = 2")
        self.assertEqual(result.status, "error")
        self.assertIn("sqrt", result.message)


class TestSystems(unittest.TestCase):
    def test_unique_solution(self) -> None:
        result = _one("x + y = 3; x - y = 1")
        self.assertEqual(result.status, "system")
        self.assertEqual(result.system_solution, {"x": "2", "y": "1"})

    def test_underdetermined(self) -> None:
        result = _one("x + y = 3; 2*x + 2*y = 6")
        self.assertEqual(result.status, "partial")
        self.assertIn("свободные", result.message)

    def test_inconsistent(self) -> None:
        result = _one("x + y = 3; x + y = 4")
        self.assertEqual(result.status, "no_solution")


class TestFilesAndReport(unittest.TestCase):
    def test_file_with_comments_and_bom(self) -> None:
        text = (
            "\ufeff# комментарий\n"
            "2*x + 3 = 7\n"
            "// ещё комментарий\n"
            "\n"
            "x^2 - 9 = 0\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "eq.txt"
            path.write_text(text, encoding="utf-8")
            results = solve_file(path)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result.status == "solved" for result in results))

    def test_lean_snippet(self) -> None:
        result = _one("x^2 - 5*x + 6 = 0")
        self.assertIn("import Mathlib", result.lean)
        self.assertIn("norm_num", result.lean)
        self.assertIn("sorry", result.lean)
        report = format_result(result, include_lean=True)
        self.assertIn("Lean 4:", report)

    def test_report_header(self) -> None:
        results = solve_text("2*x + 3 = 7\nx = x + 1")
        report = format_report(results)
        self.assertIn("Обработано уравнений: 2", report)

    def test_missing_file_error_type(self) -> None:
        with self.assertRaises(OSError):
            solve_file(REPO_ROOT / "does-not-exist-equations.txt")


if __name__ == "__main__":
    unittest.main()
