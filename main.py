#!/usr/bin/env python3
"""
VortexCode — thin root launcher.

Source layout:
    src/vortexcode/launcher/  — startup orchestration
    src/vortexcode/           — application modules

This file only prepares import paths and delegates to the launcher.
"""

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
SRC_DIR = ROOT_DIR / "src"
for _path in (ROOT_DIR, SRC_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from vortexcode.launcher.cli import main

if __name__ == "__main__":
    main()
