"""Tests for computer-use, permission window gate, wallpaper backups and TTL."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.desktop.computer import (
    ComputerUse,
    PermissionAnswer,
    PermissionDenied,
    PermissionGate,
)
from vortexcode.security.backup_vault import BackupVault
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv


class FakeGate:
    def __init__(self, allowed: bool = True, remember_seconds: float = 0.0) -> None:
        self.allowed = allowed
        self.remember_seconds = remember_seconds
        self.calls: list[tuple[str, str, str]] = []

    def request(self, category: str, title: str, details: str = "") -> PermissionAnswer:
        self.calls.append((category, title, details))
        return PermissionAnswer(
            self.allowed,
            self.remember_seconds if self.allowed else 0.0,
            "allowed" if self.allowed else "denied by test",
        )


class FakeInputBackend:
    name = "fake-input"

    def __init__(self, size: tuple[int, int] = (1920, 1080)) -> None:
        self.size = size
        self.calls: list[tuple[object, ...]] = []
        self.position_value: tuple[int, int] | None = None
        self.closed = False

    def screen_size(self) -> tuple[int, int] | None:
        return self.size

    def mouse_move(self, x: int, y: int) -> None:
        self.calls.append(("move", int(x), int(y)))
        self.position_value = (int(x), int(y))

    def button(self, button: str, pressed: bool) -> None:
        self.calls.append(("button", button, bool(pressed)))

    def scroll(self, direction: str, amount: int) -> None:
        self.calls.append(("scroll", direction, int(amount)))

    def type_text(self, text: str) -> None:
        self.calls.append(("type_text", text))

    def key_combo(self, tokens: list[str]) -> None:
        self.calls.append(("key_combo", list(tokens)))

    def position(self) -> tuple[int, int] | None:
        return self.position_value

    def close(self) -> None:
        self.closed = True


class FakeGsettingsRunner:
    def __init__(self, values: dict[tuple[str, str], str]) -> None:
        self.values = dict(values)
        self.commands: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(argv))
        if argv[0] == "gsettings":
            action = argv[1] if len(argv) > 1 else ""
            if action == "get":
                key = (argv[2], argv[3])
                value = self.values.get(key)
                if value is None:
                    return subprocess.CompletedProcess(argv, 1, "", "No such key")
                return subprocess.CompletedProcess(argv, 0, value + "\n", "")
            if action == "set":
                self.values[(argv[2], argv[3])] = argv[4]
                return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


class ComputerUseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "workspace"
        self.desktop = self.root / "desktop"
        self.workspace.mkdir()
        self.desktop.mkdir()
        self.image_path = self.desktop / "wall.png"
        Image.new("RGB", (64, 48), (40, 80, 160)).save(self.image_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _computer(self, *, gate: FakeGate | None = None, backend: FakeInputBackend | None = None,
                  runner: object | None = None, screenshot_backend: object | None = None) -> tuple[ComputerUse, FakeGate, FakeInputBackend]:
        gate = gate or FakeGate(True)
        backend = backend or FakeInputBackend()
        computer = ComputerUse(
            workspace_dir=self.workspace,
            desktop_dir=self.desktop,
            gate=gate,
            input_backend=backend,
            runner=runner or FakeGsettingsRunner({}),
            screenshot_backend=screenshot_backend,
            gsettings_binary="gsettings",
            xdotool_binary="xdotool",
            screenshots_dir=self.desktop / "VortexScreenshots",
            screen_size=(1920, 1080),
            auto_cleanup_backups=False,
        )
        return computer, gate, backend

    def test_permission_denied_blocks_mouse_action(self) -> None:
        computer, gate, backend = self._computer(gate=FakeGate(False))
        try:
            with self.assertRaises(PermissionDenied):
                computer.mouse_move(10, 20)
            self.assertEqual(backend.calls, [])
            self.assertEqual(gate.calls[0][0], "mouse")
        finally:
            computer.close()

    def test_virtual_mouse_click_drag_scroll_and_keyboard(self) -> None:
        computer, gate, backend = self._computer()
        try:
            self.assertIn("перемещён", computer.mouse_move(100, 120))
            self.assertEqual(computer.mouse.position, (100, 120))
            self.assertIn("Клик", computer.mouse_click(200, 220, button="right"))
            self.assertIn("×2", computer.mouse_double_click(210, 230))
            self.assertIn("Перетаскивание", computer.mouse_drag(10, 10, 50, 60))
            self.assertIn("Прокрутка", computer.mouse_scroll("down", 4))
            self.assertIn("Введён текст", computer.type_text("Привет, мир!"))
            self.assertIn("Комбинация", computer.hotkey("ctrl+l"))
            self.assertIn("Нажато", computer.press_key("Return"))

            self.assertIn(("move", 100, 120), backend.calls)
            self.assertIn(("button", "right", True), backend.calls)
            self.assertIn(("button", "right", False), backend.calls)
            self.assertIn(("scroll", "down", 4), backend.calls)
            self.assertIn(("type_text", "Привет, мир!"), backend.calls)
            self.assertIn(("key_combo", ["ctrl", "l"]), backend.calls)
            self.assertIn(("key_combo", ["Return"]), backend.calls)
            categories = [call[0] for call in gate.calls]
            self.assertIn("mouse", categories)
            self.assertIn("keyboard", categories)
        finally:
            computer.close()
        self.assertTrue(backend.closed)

    def test_coordinates_outside_screen_rejected(self) -> None:
        computer, _gate, backend = self._computer()
        try:
            with self.assertRaises(Exception) as ctx:
                computer.mouse_move(5000, 20)
            self.assertIn("вне экрана", str(ctx.exception))
            self.assertEqual(backend.calls, [])
        finally:
            computer.close()

    def test_screenshot_backend_and_permission(self) -> None:
        target = self.desktop / "shot.png"
        gate = FakeGate(True)

        def fake_capture(path: Path) -> str:
            Image.new("RGB", (32, 24), (10, 200, 30)).save(path)
            return "fake-shot"

        computer = ComputerUse(
            workspace_dir=self.workspace,
            desktop_dir=self.desktop,
            gate=gate,
            input_backend=FakeInputBackend(),
            runner=FakeGsettingsRunner({}),
            screenshot_backend=fake_capture,
            screenshots_dir=self.desktop / "VortexScreenshots",
            screen_size=(1920, 1080),
            auto_cleanup_backups=False,
        )
        try:
            result = computer.screenshot(str(target))
            self.assertEqual(result["path"], str(target.resolve()))
            self.assertEqual(result["width"], 32)
            self.assertEqual(result["height"], 24)
            self.assertEqual(result["backend"], "fake-shot")
            self.assertTrue(target.is_file())
            self.assertEqual(gate.calls[-1][0], "screenshot")
        finally:
            computer.close()

    def test_wallpaper_backup_restore_and_24h_cleanup(self) -> None:
        initial = {
            ("org.gnome.desktop.background", "picture-uri"): "'file:///old.png'",
            ("org.gnome.desktop.background", "picture-uri-dark"): "'file:///old-dark.png'",
        }
        runner = FakeGsettingsRunner(initial)
        computer, gate, _backend = self._computer(runner=runner)
        try:
            result = computer.set_wallpaper(str(self.image_path))
            self.assertEqual(result["ttl_hours"], 24.0)
            self.assertIn("org.gnome.desktop.background|picture-uri", result["changed"])
            self.assertEqual(gate.calls[-1][0], "wallpaper")

            backup_id = result["backup_id"]
            record = computer.vault.get(backup_id)
            self.assertIsNotNone(record)
            assert record is not None
            self.assertAlmostEqual(record.expires_at - record.created_at, 86400.0, places=3)
            self.assertEqual(
                record.data["settings"]["org.gnome.desktop.background|picture-uri"],
                "'file:///old.png'",
            )
            new_uri = self.image_path.resolve().as_uri()
            self.assertIn(new_uri, runner.values[("org.gnome.desktop.background", "picture-uri")])
            self.assertIn(new_uri, runner.values[("org.gnome.desktop.background", "picture-uri-dark")])

            # 24h backup stays until TTL and is removed automatically after it.
            self.assertEqual(computer.vault.cleanup_expired(now=record.created_at + 86399.0), [])
            self.assertIsNotNone(computer.vault.get(backup_id))

            restored = computer.restore_wallpaper(backup_id)
            self.assertTrue(restored["consumed"])
            self.assertEqual(
                runner.values[("org.gnome.desktop.background", "picture-uri")],
                "'file:///old.png'",
            )
            self.assertIsNone(computer.vault.get(backup_id))

            # Second backup expires after 24 hours and is deleted by cleanup.
            second = computer.set_wallpaper(str(self.image_path))
            record2 = computer.vault.get(second["backup_id"])
            assert record2 is not None
            removed = computer.vault.cleanup_expired(now=record2.created_at + 86401.0)
            self.assertIn(second["backup_id"], removed)
            self.assertIsNone(computer.vault.get(second["backup_id"]))
        finally:
            computer.close()

    def test_permission_gate_subprocess_and_cache(self) -> None:
        script = self.root / "fake_dialog.py"
        script.write_text(
            "import json,sys\n"
            "print(json.dumps({'allowed': True, 'remember_seconds': 600, 'reason': 'ok'}))\n",
            encoding="utf-8",
        )
        gate = PermissionGate(timeout=5, dialog_script=script)
        with mock.patch.dict(os.environ, {"DISPLAY": ":99", "WAYLAND_DISPLAY": ""}, clear=False):
            first = gate.request("mouse", "Клик", "x=1")
            second = gate.request("mouse", "Клик", "x=2")
        self.assertTrue(first.allowed)
        self.assertTrue(second.allowed)
        self.assertIn("разрешено ранее", second.message)

    def test_backup_vault_files_and_ttl(self) -> None:
        vault = BackupVault(self.root / "vault", auto_cleanup=False, external_cleanup=False)
        original = self.root / "original.txt"
        original.write_text("v1", encoding="utf-8")
        record = vault.create("files", files=[original], data={"x": 1})
        original.write_text("v2", encoding="utf-8")
        restored = vault.restore_files(record.id)
        self.assertEqual(restored.id, record.id)
        self.assertEqual(original.read_text(encoding="utf-8"), "v1")
        vault.mark_used(record.id)
        self.assertIsNone(vault.get(record.id))

        record2 = vault.create("ttl", data={"y": 2}, ttl_seconds=86400)
        self.assertEqual(vault.cleanup_expired(now=record2.created_at + 100), [])
        self.assertIsNotNone(vault.get(record2.id))
        removed = vault.cleanup_expired(now=record2.created_at + 86401)
        self.assertIn(record2.id, removed)
        self.assertIsNone(vault.get(record2.id))
        vault.close()

    def test_set_clipboard_text_uses_wl_copy(self) -> None:
        import vortexcode.desktop as desktop_mod

        calls: list[tuple[list[str], str | None]] = []

        class _Proc:
            returncode = 0

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs.get("input")))
            return _Proc()

        with mock.patch.object(
            desktop_mod.shutil, "which", side_effect=lambda name: "/usr/bin/wl-copy" if name == "wl-copy" else None
        ), mock.patch.object(desktop_mod.subprocess, "run", side_effect=fake_run), mock.patch.dict(
            os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=False
        ):
            ok = desktop_mod.set_clipboard_text("https://example.com/demo")
        self.assertTrue(ok)
        self.assertIn((["wl-copy"], "https://example.com/demo"), calls)

    def test_vortex_env_dispatch_integration(self) -> None:
        gate = FakeGate(True)
        backend = FakeInputBackend()
        runner = FakeGsettingsRunner({})

        def fake_capture(path: Path) -> str:
            Image.new("RGB", (16, 12), (1, 2, 3)).save(path)
            return "fake"

        computer = ComputerUse(
            workspace_dir=self.workspace,
            desktop_dir=self.desktop,
            gate=gate,
            input_backend=backend,
            runner=runner,
            screenshot_backend=fake_capture,
            gsettings_binary="gsettings",
            xdotool_binary="xdotool",
            screenshots_dir=self.desktop / "VortexScreenshots",
            screen_size=(1920, 1080),
            auto_cleanup_backups=False,
        )
        env = VortexEnv(EnvironmentConfig(workspace_dir=self.workspace))
        env._computer_use = computer
        try:
            status = env.communicate("computer_status")
            self.assertIn("УПРАВЛЕНИЕ КОМПЬЮТЕРОМ", status)
            move = env.communicate("mouse_move 50 60")
            self.assertIn("Курсор перемещён", move)
            self.assertIn(("move", 50, 60), backend.calls)
            shot = env.communicate("screenshot shot.png")
            self.assertIn("Скриншот сохранён", shot)
            self.assertTrue((self.desktop / "shot.png").is_file())
            self.assertGreaterEqual(len(env.attachments.records), 1)
            gate.allowed = False
            denied = env.communicate("type_text hello")
            self.assertIn("⛔", denied)
            self.assertNotIn(("type_text", "hello"), backend.calls)
        finally:
            env.close()
        self.assertTrue(backend.closed)


if __name__ == "__main__":
    unittest.main()
