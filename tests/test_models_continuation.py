"""Tests for auto-continuation of truncated model output."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.agent.models import ColabBridgeModel

_TRUNCATED = '''```write_file "bot.py"
#!/usr/bin/env python3
import os


def safe_repo_path(rel: str):
    """doc"""
    if not rel:
'''


class TestModelContinuation(unittest.TestCase):
    def test_fence_prefixed_write_is_detected_as_truncated(self) -> None:
        self.assertTrue(ColabBridgeModel._needs_continuation(_TRUNCATED, "length"))
        self.assertTrue(ColabBridgeModel._needs_continuation(_TRUNCATED, "stop"))

    def test_repair_adds_end_marker_for_fence_prefixed_write(self) -> None:
        repaired = ColabBridgeModel._repair_incomplete_block(_TRUNCATED)
        self.assertIn("end_of_file", repaired)
        self.assertEqual(repaired.count("```") % 2, 0)

    def test_stitch_continuation_completes_block(self) -> None:
        head, _tail = ColabBridgeModel._prepare_clean_head(_TRUNCATED)
        continuation = "        return None\n    return rel\nend_of_file\n```\n"
        merged = ColabBridgeModel._stitch_continuation(head, continuation)
        self.assertIn("return rel", merged)
        self.assertIn("end_of_file", merged)
        self.assertFalse(ColabBridgeModel._needs_continuation(merged, "stop"))


if __name__ == "__main__":
    unittest.main()
