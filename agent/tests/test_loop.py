from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent.config import AgentConfig
from agent.loop import Agent
from agent.provider import AssistantMessage, MockProvider, ToolCall
from agent.session import SessionStore
from agent.tools import build_default_registry


class AlwaysToolProvider:
    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AssistantMessage:
        return AssistantMessage(
            content="",
            tool_calls=[ToolCall(id="call_loop", name="glob", arguments='{"pattern": "*"}')],
        )


class LoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "README.md").write_text("# Demo\nhello world\n", encoding="utf-8")
        (self.root / "a.txt").write_text("a\n", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "b.py").write_text("print(1)\n", encoding="utf-8")
        self.config = AgentConfig(
            workspace=self.root,
            max_steps=4,
            session_dir=self.root / "state",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_mock_provider_runs_real_tools_and_persists_session(self) -> None:
        store_path = self.config.session_dir / "sessions.db"
        with SessionStore(store_path) as store:
            agent = Agent(
                MockProvider(),
                build_default_registry(),
                self.config,
                store=store,
            )
            result = agent.run("Прочитай README моего проекта и перечисли файлы")
            self.assertEqual(result.stop_reason, "completed")
            self.assertEqual(result.steps, 2)
            self.assertIsNotNone(result.session_id)
            self.assertIn("README.md", result.text)
            self.assertIn("a.txt", result.text)
            self.assertIn("sub/b.py", result.text)
            self.assertIn("MockProvider", result.text)
            stored = store.load(result.session_id or "")
            self.assertGreaterEqual(len(stored), 5)
            roles = [message["role"] for message in stored]
            self.assertEqual(roles[0], "user")
            self.assertIn("tool", roles)
            self.assertEqual(roles[-1], "assistant")

    def test_max_steps_stop(self) -> None:
        agent = Agent(
            AlwaysToolProvider(),
            build_default_registry(),
            self.config,
        )
        result = agent.run("loop forever")
        self.assertEqual(result.stop_reason, "max_steps")
        self.assertEqual(result.steps, 4)


if __name__ == "__main__":
    unittest.main()
