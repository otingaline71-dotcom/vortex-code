"""Hook interfaces for observing and streaming VortexCode agent execution."""

from __future__ import annotations

from typing import Any, Callable
from vortexcode.types import AgentInfo, StepOutput, Trajectory


class AbstractAgentHook:
    def on_init(self, *, agent: Any) -> None:
        pass

    def on_run_start(self) -> None:
        pass

    def on_step_start(self) -> None:
        pass

    def on_actions_generated(self, *, step: StepOutput) -> None:
        pass

    def on_action_started(self, *, step: StepOutput) -> None:
        pass

    def on_action_executed(self, *, step: StepOutput) -> None:
        pass

    def on_step_done(self, *, step: StepOutput, info: AgentInfo) -> None:
        pass

    def on_run_done(self, *, trajectory: Trajectory, info: AgentInfo) -> None:
        pass


class CombinedAgentHook(AbstractAgentHook):
    def __init__(self, hooks: list[AbstractAgentHook] | None = None):
        self._hooks: list[AbstractAgentHook] = hooks or []

    def add_hook(self, hook: AbstractAgentHook) -> None:
        self._hooks.append(hook)

    @property
    def hooks(self) -> list[AbstractAgentHook]:
        return self._hooks

    def on_init(self, *, agent: Any) -> None:
        for h in self._hooks:
            h.on_init(agent=agent)

    def on_run_start(self) -> None:
        for h in self._hooks:
            h.on_run_start()

    def on_step_start(self) -> None:
        for h in self._hooks:
            h.on_step_start()

    def on_actions_generated(self, *, step: StepOutput) -> None:
        for h in self._hooks:
            h.on_actions_generated(step=step)

    def on_action_started(self, *, step: StepOutput) -> None:
        for h in self._hooks:
            h.on_action_started(step=step)

    def on_action_executed(self, *, step: StepOutput) -> None:
        for h in self._hooks:
            h.on_action_executed(step=step)

    def on_step_done(self, *, step: StepOutput, info: AgentInfo) -> None:
        for h in self._hooks:
            h.on_step_done(step=step, info=info)

    def on_run_done(self, *, trajectory: Trajectory, info: AgentInfo) -> None:
        for h in self._hooks:
            h.on_run_done(trajectory=trajectory, info=info)


class CallbackAgentHook(AbstractAgentHook):
    """Forwards live step events to a callback (used by Client Port Server & TUI)."""

    def __init__(self, callback: Callable[[str, dict[str, Any]], None]):
        self.callback = callback

    def on_step_start(self) -> None:
        self.callback("step_start", {})

    def on_actions_generated(self, *, step: StepOutput) -> None:
        self.callback("action_generated", {"thought": step.thought, "action": step.action})

    def on_step_done(self, *, step: StepOutput, info: AgentInfo) -> None:
        self.callback(
            "step_done",
            {
                "thought": step.thought,
                "action": step.action,
                "observation": step.observation,
                "state": step.state,
                "done": step.done,
                "exit_status": step.exit_status,
            },
        )
