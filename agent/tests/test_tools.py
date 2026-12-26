from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent.tools import ToolContext, build_default_registry


def _command(argv: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    import shlex

    return shlex.join(argv)


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.registry = build_default_registry()
        self.ctx = ToolContext(workspace=self.root, max_output_chars=4000)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def call(self, name: str, **arguments: object):
        return self.registry.execute(name, arguments, self.ctx)

    def test_registry_names_and_aliases(self) -> None:
        self.assertEqual(
            set(self.registry.names()),
            {"read", "write", "edit", "shell", "glob", "grep"},
        )
        self.assertIsNotNone(self.registry.get("edit_file"))
        self.assertIsNotNone(self.registry.get("bash"))

    def test_write_read_and_path_boundary(self) -> None:
        written = self.call("write", path="nested/hello.txt", content="alpha\nbeta\ngamma\n")
        self.assertFalse(written.is_error)
        self.assertIn("Created file successfully", written.output)

        read = self.call("read", path="nested/hello.txt", offset=2, limit=1)
        self.assertFalse(read.is_error)
        self.assertEqual(read.output, "2: beta")

        directory = self.call("read", path="nested")
        self.assertIn("hello.txt", directory.output)

        outside = self.call("read", path="../outside.txt")
        self.assertTrue(outside.is_error)
        self.assertIn("outside the workspace", outside.output)

    def test_edit_failure_and_uniqueness(self) -> None:
        self.call("write", path="a.txt", content="hello world\nhello world\n")

        missing = self.call("edit", path="a.txt", oldString="not-there", newString="x")
        self.assertTrue(missing.is_error)
        self.assertIn("Could not find oldString", missing.output)

        same = self.call("edit", path="a.txt", oldString="hello", newString="hello")
        self.assertTrue(same.is_error)
        self.assertIn("identical", same.output)

        ambiguous = self.call("edit", path="a.txt", oldString="hello", newString="bye")
        self.assertTrue(ambiguous.is_error)
        self.assertIn("Found 2 matches", ambiguous.output)

        replaced = self.call(
            "edit", path="a.txt", oldString="hello", newString="bye", replaceAll=True
        )
        self.assertFalse(replaced.is_error)
        self.assertIn("2 replacements", replaced.output)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "bye world\nbye world\n")

    def test_edit_supports_snake_case_alias(self) -> None:
        self.call("write", path="alias.txt", content="foo bar\n")
        result = self.call(
            "edit_file",
            path="alias.txt",
            old_string="foo",
            new_string="baz",
        )
        self.assertFalse(result.is_error)
        self.assertEqual((self.root / "alias.txt").read_text(encoding="utf-8"), "baz bar\n")

    def test_edit_preserves_crlf(self) -> None:
        path = self.root / "crlf.txt"
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write("a\r\nb\r\n")
        result = self.call("edit", path="crlf.txt", oldString="a\nb", newString="a\nc")
        self.assertFalse(result.is_error, result.output)
        self.assertEqual(path.read_bytes(), b"a\r\nc\r\n")

    def test_edit_typographic_and_trailing_whitespace_fallback(self) -> None:
        self.call("write", path="quotes.txt", content="don’t stop\n")
        result = self.call("edit", path="quotes.txt", oldString="don't", newString="do not")
        self.assertFalse(result.is_error, result.output)
        self.assertEqual((self.root / "quotes.txt").read_text(encoding="utf-8"), "do not stop\n")

        self.call("write", path="trailing.txt", content="alpha  \nbeta   \ngamma\n")
        result = self.call(
            "edit",
            path="trailing.txt",
            oldString="alpha\nbeta",
            newString="alpha\nBETA",
        )
        self.assertFalse(result.is_error, result.output)
        self.assertEqual(
            (self.root / "trailing.txt").read_text(encoding="utf-8"),
            "alpha\nBETA\ngamma\n",
        )

    def test_glob_and_grep(self) -> None:
        self.call("write", path="a.py", content="needle one\n")
        self.call("write", path="sub/b.py", content="Needle two\nother needle\n")
        self.call("write", path="sub/c.txt", content="needle text\n")
        self.call("write", path=".hidden.py", content="needle hidden\n")

        globbed = self.call("glob", pattern="**/*.py")
        self.assertIn("a.py", globbed.output)
        self.assertIn("sub/b.py", globbed.output)
        self.assertNotIn(".hidden.py", globbed.output)
        self.assertIn("No files found", self.call("glob", pattern="**/*.nomatch").output)

        hidden = self.call("glob", pattern="**/*.py", hidden=True)
        self.assertIn(".hidden.py", hidden.output)

        grep_literal = self.call("grep", pattern="needle", include="*.py", literal=True)
        self.assertIn("a.py:", grep_literal.output)
        self.assertIn("sub/b.py:", grep_literal.output)
        self.assertNotIn("sub/c.txt", grep_literal.output)

        grep_case = self.call(
            "grep", pattern="Needle", include="*.py", literal=True, caseSensitive=True
        )
        self.assertIn("sub/b.py:", grep_case.output)
        self.assertNotIn("a.py:", grep_case.output)

        limited = self.call("grep", pattern="needle", literal=True, limit=1)
        self.assertIn("Results are truncated", limited.output)

    def test_shell_success_and_timeout(self) -> None:
        result = self.call("shell", command=_command([sys.executable, "-c", "print('shell-ok')"]))
        self.assertFalse(result.is_error)
        self.assertIn("exitCode: 0", result.output)
        self.assertIn("shell-ok", result.output)

        timeout = self.call(
            "shell",
            command=_command([sys.executable, "-c", "import time; time.sleep(2)"]),
            timeout=50,
        )
        self.assertFalse(timeout.is_error)
        self.assertIn("signal: timeout", timeout.output)


if __name__ == "__main__":
    unittest.main()
