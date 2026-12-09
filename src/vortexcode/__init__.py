"""
VortexCode — Autonomous Agent-Computer Interface (ACI) Harness
for Software Engineering (OpenCode) & Offensive/Defensive Cybersecurity (EnIGMA-style),
with native Google Colab Local LLM Bridge, Client Listener Port, and Multimodal Attachments.
"""

from pathlib import Path
import sys

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

__version__ = "1.1.0"
__app_name__ = "VortexCode"

PACKAGE_DIR = Path(__file__).resolve().parent


def _detect_repo_root() -> Path:
    for candidate in (PACKAGE_DIR.parent, *PACKAGE_DIR.parents):
        if (candidate / "pyproject.toml").is_file() and (candidate / "config").is_dir():
            return candidate
    return PACKAGE_DIR.parent


REPO_ROOT = _detect_repo_root()
CONFIG_DIR = REPO_ROOT / "config"
TOOLS_DIR = REPO_ROOT / "tools"
