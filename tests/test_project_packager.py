"""Tests for per-project folders, launchers and desktop shortcuts."""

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

from vortexcode.projects.packager import (
    generate_requirements,
    copy_files_to_project,
    detect_entry,
    finalize_project,
    prepare_project,
    project_name_for,
)


class TestProjectPackager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.desktop = self.tmp / "Desktop"
        self.desktop.mkdir()
        os.environ["VORTEX_DESKTOP_DIR"] = str(self.desktop)
        os.environ["VORTEX_PROJECTS_DIR"] = str(self.desktop / "VortexProjects")

    def tearDown(self) -> None:
        os.environ.pop("VORTEX_DESKTOP_DIR", None)
        os.environ.pop("VORTEX_PROJECTS_DIR", None)

    def test_prepare_and_finalize(self) -> None:
        project = prepare_project("Calculator")
        directory = Path(project.directory)
        (directory / "calculator.py").write_text("print(2 + 2)\n", encoding="utf-8")
        info = finalize_project("Calculator", directory)
        self.assertTrue(Path(info.entry).is_file())
        self.assertEqual(Path(info.entry).name, "calculator.py")
        self.assertTrue(Path(info.launcher).is_file())
        self.assertTrue((directory / "run.cmd").is_file())
        self.assertTrue((directory / "README.md").is_file())
        self.assertIn("exec python3", (directory / "run.sh").read_text(encoding="utf-8"))
        self.assertTrue(Path(info.shortcut).is_file())
        desktop_text = Path(info.shortcut).read_text(encoding="utf-8")
        self.assertIn("xdg-open", desktop_text)
        self.assertIn("Terminal=true", desktop_text)
        self.assertIn("run.sh", desktop_text)
        self.assertTrue(Path(info.folder_link).exists() or Path(info.folder_link).is_symlink())
        self.assertEqual(Path(info.launcher).stat().st_mode & 0o111, 0o111)

    def test_copy_files_does_not_move_source(self) -> None:
        source_dir = self.tmp / "source"
        source_dir.mkdir()
        source = source_dir / "main.py"
        source.write_text("print('hi')\n", encoding="utf-8")
        info = copy_files_to_project("Demo", [str(source)])
        self.assertTrue(source.exists())
        copied = Path(info.directory) / "main.py"
        self.assertTrue(copied.exists())
        self.assertEqual(Path(info.entry), copied)

    def test_detect_entry_priority(self) -> None:
        directory = self.tmp / "proj"
        directory.mkdir()
        (directory / "helper.py").write_text("x=1\n", encoding="utf-8")
        (directory / "main.py").write_text("y=2\n", encoding="utf-8")
        self.assertEqual(detect_entry(directory).name, "main.py")
        self.assertEqual(detect_entry(directory, "helper.py").name, "helper.py")

    def test_requirements_from_imports(self) -> None:
        directory = self.tmp / "botproj"
        directory.mkdir()
        (directory / "bot.py").write_text("import telebot\nimport requests\nimport os\n", encoding="utf-8")
        req = generate_requirements(directory)
        self.assertIsNotNone(req)
        text = req.read_text(encoding="utf-8")
        self.assertIn("pyTelegramBotAPI", text)
        self.assertIn("requests", text)
        self.assertNotIn("os\n", text)

    def test_project_name(self) -> None:
        self.assertEqual(project_name_for("напиши мне калькулятор на python"), "Calculator")
        self.assertEqual(project_name_for("сделай телеграм бота"), "Telegram Bot")


if __name__ == "__main__":
    unittest.main()
