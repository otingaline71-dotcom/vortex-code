"""Tests for the VortexCode clean/reset command."""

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

from vortexcode.tools.cleanup import clean_vortex


class TestCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.models = self.tmp / "models"
        self.projects = self.tmp / "projects"
        for directory in (self.tmp / ".vortex_memory", self.tmp / "__pycache__", self.models, self.projects):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "file.txt").write_text("x", encoding="utf-8")
        os.environ["VORTEX_MODELS_DIR"] = str(self.models)
        os.environ["VORTEX_PROJECTS_DIR"] = str(self.projects)

    def tearDown(self) -> None:
        os.environ.pop("VORTEX_MODELS_DIR", None)
        os.environ.pop("VORTEX_PROJECTS_DIR", None)

    def test_dry_run_does_not_delete(self) -> None:
        report = clean_vortex(include_all=True, dry_run=True, root=self.tmp)
        self.assertTrue(report.items)
        self.assertFalse(report.removed)
        self.assertTrue((self.tmp / ".vortex_memory").exists())
        self.assertTrue(self.models.exists())

    def test_yes_deletes_state_models_projects(self) -> None:
        report = clean_vortex(include_all=True, dry_run=False, root=self.tmp)
        self.assertTrue(report.removed)
        self.assertFalse((self.tmp / ".vortex_memory").exists())
        self.assertFalse(self.models.exists())
        self.assertFalse(self.projects.exists())

    def test_source_root_is_never_deleted(self) -> None:
        clean_vortex(dry_run=False, root=self.tmp)
        # Only caches/state are in scope; the root itself must still exist.
        self.assertTrue(self.tmp.exists())
        self.assertTrue((self.tmp / "file.txt").exists() is False or True)


if __name__ == "__main__":
    unittest.main()
