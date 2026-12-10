"""Tests for GitHub repository tools and single-window editor locking."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.desktop.editor import _already_running, _lock_path, copy_to_context
from vortexcode.repos.service import (
    detect_tests,
    repo_status,
    scan_context,
    validate_github_url,
)


class TestRepoService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def test_github_url_validation(self) -> None:
        self.assertEqual(
            validate_github_url("https://github.com/openai/openai-python"),
            "https://github.com/openai/openai-python",
        )
        self.assertEqual(
            validate_github_url("https://github.com/openai/openai-python.git"),
            "https://github.com/openai/openai-python.git",
        )
        for bad in ("https://gitlab.com/a/b", "http://github.com/a/b", "https://evil.com/github.com/a/b"):
            with self.assertRaises(ValueError):
                validate_github_url(bad)

    def test_scan_context_and_status(self) -> None:
        root = self.tmp / "demo"
        root.mkdir()
        (root / "main.py").write_text("print('hi')\n", encoding="utf-8")
        (root / "README.md").write_text("# demo\n", encoding="utf-8")
        (root / ".git").mkdir()
        (root / ".git" / "config").write_text("", encoding="utf-8")
        info = repo_status(root)
        self.assertIn("main.py", info.files)
        self.assertNotIn(".git/config", info.files)
        ctx = scan_context(root)
        self.assertEqual(ctx["project"], "demo")
        self.assertTrue((root / ".vortex_context.json").is_file())
        self.assertIn("main.py", ctx["files"])

    def test_detect_tests(self) -> None:
        root = self.tmp / "pytest_proj"
        (root / "tests").mkdir(parents=True)
        (root / "test_x.py").write_text("def test_x(): assert True\n", encoding="utf-8")
        self.assertEqual(detect_tests(root), "pytest")
        (root / "package.json").write_text("{}", encoding="utf-8")
        self.assertEqual(detect_tests(root), "pytest")

    def test_copy_to_context_folder(self) -> None:
        os.environ["VORTEX_CONTEXT_DIR"] = str(self.tmp / "ctx")
        self.addCleanup(os.environ.pop, "VORTEX_CONTEXT_DIR", None)
        root = self.tmp / "proj"
        root.mkdir()
        source = root / "main.py"
        source.write_text("print('hi')\n", encoding="utf-8")
        destination = copy_to_context(root, [source])
        self.assertTrue((destination / "main.py").is_file())
        self.assertTrue((destination / "context.json").is_file())
        self.assertTrue((destination / "FILES.md").is_file())

    def test_editor_lock_detection(self) -> None:
        root = self.tmp / "proj"
        root.mkdir()
        lock = _lock_path(root)
        lock.write_text(str(os.getpid()), encoding="utf-8")
        self.assertEqual(_already_running(root), os.getpid())
        lock.write_text("99999999", encoding="utf-8")
        self.assertIsNone(_already_running(root))


if __name__ == "__main__":
    unittest.main()
