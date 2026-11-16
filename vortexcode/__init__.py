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

__version__ = "1.0.0"
__app_name__ = "VortexCode"

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
CONFIG_DIR = REPO_ROOT / "config"
TOOLS_DIR = REPO_ROOT / "tools"
