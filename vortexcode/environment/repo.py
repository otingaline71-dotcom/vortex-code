"""Repository & Workspace state management (git diff, snapshots, reset)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Literal

from pydantic import BaseModel


class RepoConfig(BaseModel):
    path: Path = Path(".")
    reset_on_start: bool = False
    type: Literal["local", "git"] = "local"

    def get_git_diff(self, cwd: Path) -> str:
        try:
            proc = subprocess.run(
                ["git", "diff"],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=10,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout
        except Exception:
            pass
        return ""
