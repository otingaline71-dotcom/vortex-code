"""Tests for the OpenCode harness boot animation and fastfetch system card."""

from __future__ import annotations

import io
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rich.console import Console

from vortexcode.launcher.boot import (
    reset_boot_state,
    run_harness_boot,
    run_sysinfo,
)
from vortexcode.launcher.sysinfo import (
    OS_CHOICES,
    SystemInfo,
    _fastfetch_logo_name,
    _logo_for,
    collect_sysinfo,
    format_fastfetch_text,
    harness_policy,
    normalize_os_choice,
    os_choices_table,
    render_os_picker,
    status_line,
)


def _console(buffer: io.StringIO) -> Console:
    return Console(file=buffer, force_terminal=False, width=120)


class TestSystemInfo(unittest.TestCase):
    def test_collect_fills_card(self) -> None:
        info = collect_sysinfo(workspace=REPO_ROOT, mode="docs")
        self.assertTrue(info.os_label)
        self.assertTrue(info.host)
        self.assertEqual(info.mode, "DOCS")
        text = format_fastfetch_text(info)
        for key in ("OS", "Host", "Kernel", "Shell", "CPU", "Memory", "Lean", "Mode"):
            self.assertIn(key, text)

    def test_mode_normalization(self) -> None:
        self.assertEqual(collect_sysinfo(mode="hybrid").mode, "DEFAULT")
        self.assertEqual(collect_sysinfo(mode="math-lean").mode, "MATH-LEAN")
        self.assertEqual(collect_sysinfo(mode="docs").mode, "DOCS")

    def test_status_line_format(self) -> None:
        info = SystemInfo(os_label="Linux", mode="MATH-LEAN")
        line = status_line(info)
        self.assertIn("mode: MATH-LEAN", line)
        self.assertIn("os: Linux", line)
        self.assertIn("sec: STRICT", line)
        self.assertIn("opt: LEAN", line)

    def test_policy_bounds(self) -> None:
        boot = harness_policy()["boot"]
        self.assertLessEqual(20, float(boot["min_seconds"]))
        self.assertGreaterEqual(30, float(boot["max_seconds"]))
        self.assertLessEqual(
            float(boot["min_seconds"]), float(boot["target_seconds"])
        )
        self.assertGreaterEqual(
            float(boot["max_seconds"]), float(boot["target_seconds"])
        )


class TestOsPicker(unittest.TestCase):
    def test_override_changes_logo(self) -> None:
        windows = collect_sysinfo(os_override="windows")
        self.assertTrue(windows.os_label.startswith("Windows"))
        self.assertEqual(windows.distro_id, "")
        self.assertTrue(_logo_for(windows)[0].strip())
        self.assertEqual(_fastfetch_logo_name(windows), "Windows 11_small")

        fedora = collect_sysinfo(os_override="fedora")
        self.assertEqual(fedora.distro_id, "fedora")
        self.assertTrue(_logo_for(fedora)[0].strip())
        self.assertEqual(_fastfetch_logo_name(fedora), "Fedora_small")

        macos = collect_sysinfo(os_override="macos")
        self.assertTrue(macos.os_label.startswith("macOS"))
        self.assertTrue(_logo_for(macos)[0].strip())
        self.assertEqual(_fastfetch_logo_name(macos), "macOS_small")

        raspberry = collect_sysinfo(os_override="raspberrypi")
        self.assertEqual(_fastfetch_logo_name(raspberry), "raspbian_small")

    def test_aliases(self) -> None:
        self.assertEqual(normalize_os_choice("win"), "windows")
        self.assertEqual(normalize_os_choice("osx"), "macos")
        self.assertEqual(normalize_os_choice("linuxmint"), "mint")
        self.assertEqual(normalize_os_choice("nonsense"), "")

    def test_choices_table_has_logos(self) -> None:
        table = os_choices_table()
        buffer = io.StringIO()
        Console(file=buffer, force_terminal=False, width=120).print(table)
        output = buffer.getvalue()
        for choice in OS_CHOICES:
            self.assertIn(choice.label, output)
        self.assertIn("Fedora", output)
        self.assertIn("Windows", output)

    def test_picker_returns_selected_key(self) -> None:
        buffer = io.StringIO()
        with mock.patch(
            "vortexcode.launcher.sysinfo._is_interactive", return_value=True
        ), mock.patch("builtins.input", return_value="7"):
            picked = render_os_picker(_console(buffer))
        self.assertEqual(picked, "windows")
        self.assertIn("Fedora", buffer.getvalue())


class TestBootAnimation(unittest.TestCase):
    def setUp(self) -> None:
        reset_boot_state()

    def tearDown(self) -> None:
        reset_boot_state()

    def test_sysinfo_renders_without_animation(self) -> None:
        buffer = io.StringIO()
        info = run_sysinfo(workspace=REPO_ROOT, mode="docs", console=_console(buffer))
        output = buffer.getvalue()
        self.assertIn("VortexCode", output)
        self.assertIn("OS", output)
        self.assertIn("DOCS", output)
        self.assertTrue(info.os_label)

    def test_quick_boot_is_fast(self) -> None:
        buffer = io.StringIO()
        started = time.monotonic()
        info = run_harness_boot(
            workspace=REPO_ROOT,
            mode="hybrid",
            quick=True,
            show_card=True,
            console=_console(buffer),
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertTrue(info.os_label)
        output = buffer.getvalue()
        self.assertIn("Готово", output)
        self.assertIn("DEFAULT", output)

    def test_forced_animation_respects_seconds_override(self) -> None:
        buffer = io.StringIO()
        original = os.environ.get("VORTEX_BOOT_SECONDS")
        try:
            os.environ["VORTEX_BOOT_SECONDS"] = "0.3"
            started = time.monotonic()
            run_harness_boot(
                workspace=REPO_ROOT,
                mode="docs",
                force=True,
                show_card=True,
                console=_console(buffer),
            )
            elapsed = time.monotonic() - started
        finally:
            if original is None:
                os.environ.pop("VORTEX_BOOT_SECONDS", None)
            else:
                os.environ["VORTEX_BOOT_SECONDS"] = original
        self.assertLess(elapsed, 4.0)
        self.assertIn("TUI BOOT", buffer.getvalue())

    def test_repeat_boot_collapses_to_quick(self) -> None:
        first = io.StringIO()
        run_harness_boot(workspace=REPO_ROOT, quick=True, console=_console(first))
        buffer = io.StringIO()
        started = time.monotonic()
        run_harness_boot(workspace=REPO_ROOT, console=_console(buffer))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertIn("Готово", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
