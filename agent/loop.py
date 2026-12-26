"""Agent loop: model request -> tool calls -> tool results -> next step.

Provenance: adapted from OpenCode's session runner under the MIT licence,
https://github.com/sst/opencode, commit 7494995:

- packages/core/src/session/runner/llm.ts
- packages/core/src/session/runner/step.ts
- packages/core/src/session/runner/index.ts

The Python port preserves the central loop and tool-call protocol while
omitting OpenCode's event-sourced compaction/reload machinery.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .config import AgentConfig
from .prompt import build_system_prompt
from .provider import AssistantMessage, Provider
from .session import SessionStore
from .tools.registry import ToolContext, ToolRegistry, ToolResult

ToolCallback = Callable[[str, str, ToolResult], None]


@dataclass
class AgentRunResult:
    text: str
    steps: int
    session_id: str | None
    messages: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = "completed"


class Agent:
    def __init__(
        self,
        provider: Provider,
        registry: ToolRegistry,
        config: AgentConfig,
        *,
        store: SessionStore | None = None,
        session_id: str | None = None,
    ) -> None:
        self.provider = provider
        self.registry = registry
        self.config = config
        self.store = store
        self.session_id = session_id
        self.messages: list[dict[str, Any]] = []
        self.context = ToolContext(
            workspace=config.workspace,
            allow_external_paths=config.allow_external_paths,
            max_output_chars=config.max_output_chars,
            session_id=session_id,
            session_dir=config.session_dir,
        )

        if self.store is not None and self.session_id:
            if not self.store.exists(self.session_id):
                self.store.create(session_id=self.session_id)
            else:
                self.messages = self.store.load(self.session_id)

    def _append(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        if self.store is not None and self.session_id:
            self.store.append(self.session_id, message)

    def _ensure_session(self, prompt: str) -> None:
        if self.store is None:
            return
        if not self.session_id:
            self.session_id = self.store.create(title=prompt[:120])
            self.context.session_id = self.session_id
        elif not self.store.exists(self.session_id):
            self.store.create(title=prompt[:120], session_id=self.session_id)

    def run(self, prompt: str, *, on_tool: ToolCallback | None = None) -> AgentRunResult:
        if not prompt.strip():
            raise ValueError("Prompt must not be empty")
        self._ensure_session(prompt)
        self._append({"role": "user", "content": prompt})

        tool_definitions = self.registry.definitions()
        system_message = {
            "role": "system",
            "content": build_system_prompt(self.registry.names()),
        }
        last_content = ""

        for step in range(1, self.config.max_steps + 1):
            request_messages = [system_message, *self.messages]
            response: AssistantMessage = self.provider.complete(
                request_messages, tool_definitions
            )
            assistant_message = response.to_openai()
            self._append(assistant_message)
            last_content = response.content

            if not response.tool_calls:
                return AgentRunResult(
                    text=response.content,
                    steps=step,
                    session_id=self.session_id,
                    messages=list(self.messages),
                    stop_reason="completed",
                )

            for call in response.tool_calls:
                result = self.registry.execute(call.name, call.arguments, self.context)
                if on_tool is not None:
                    on_tool(call.name, call.arguments, result)
                self._append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": result.output,
                    }
                )

        return AgentRunResult(
            text=last_content or f"Stopped after {self.config.max_steps} steps without a final answer.",
            steps=self.config.max_steps,
            session_id=self.session_id,
            messages=list(self.messages),
            stop_reason="max_steps",
        )
