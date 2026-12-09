"""Project packaging: folders, launchers and desktop shortcuts."""

from .packager import ProjectInfo, detect_entry, finalize_project, prepare_project

__all__ = ["ProjectInfo", "detect_entry", "finalize_project", "prepare_project"]
