"""Entrypoint for ``python -m vortexcode``.

All startup orchestration lives in :mod:`vortexcode.launcher`.
"""

from vortexcode.launcher.cli import main

__all__ = ["main"]


if __name__ == "__main__":
    main()
