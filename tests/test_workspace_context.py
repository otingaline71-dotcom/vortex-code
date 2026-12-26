"""Workspace-context regression tests for the VortexCode launcher/env."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv


class TestWorkspaceContext(unittest.TestCase):
    def _fake_harness_env(self, tmp: Path) -> tuple[VortexEnv, Path, Path]:
        workspace = tmp / "project"
        desktop = tmp / "desktop"
        (workspace / "agent").mkdir(parents=True)
        (workspace / "agent" / "config.py").write_text("VALUE = 1\n", encoding="utf-8")
        desktop.mkdir()
        env = VortexEnv(EnvironmentConfig(workspace_dir=tmp / "sandbox"))
        env.harness_root = workspace
        env.workspace_dir = workspace
        env.desktop_dir = desktop
        env.cwd = desktop
        return env, workspace, desktop

    def test_existing_project_file_restores_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, workspace, desktop = self._fake_harness_env(Path(tmp))
            try:
                self.assertEqual(env.cwd, desktop)
                prompt = (
                    "1. agent/config.py\n"
                    "Задание: проверить приоритет источников.\n"
                    "python3 -m agent config --workspace ."
                )
                found = env.prefer_workspace_for_existing_files(prompt)
                self.assertEqual(found, (workspace / "agent" / "config.py").resolve())
                self.assertEqual(env.cwd.resolve(), workspace.resolve())
                self.assertEqual(
                    env._resolve_path("agent/config.py").resolve(),
                    (workspace / "agent" / "config.py").resolve(),
                )
            finally:
                env.close()

    def test_unrelated_prompt_keeps_desktop_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, _workspace, desktop = self._fake_harness_env(Path(tmp))
            try:
                found = env.prefer_workspace_for_existing_files("создай script.py\nprint(1)")
                self.assertIsNone(found)
                self.assertEqual(env.cwd.resolve(), desktop.resolve())
            finally:
                env.close()


if __name__ == "__main__":
    unittest.main()
