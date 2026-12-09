"""Core data types for VortexCode trajectories, steps, history, and attachments."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict


class AttachmentInfo(TypedDict, total=False):
    id: str
    name: str
    path: str
    mime_type: str
    size_bytes: int
    kind: Literal["file", "image", "binary", "archive", "directory", "url", "document"]
    preview: str
    base64_data: str | None
    metadata: dict[str, Any]


class HistoryItem(TypedDict, total=False):
    role: str
    content: str | list[dict[str, Any]]
    thought: str
    action: str
    agent: str
    is_demo: bool
    message_type: Literal["system", "instance", "action", "observation", "attachment", "summarizer"]
    tags: list[str]
    cache_control: dict[str, Any] | None
    tool_calls: list[dict[str, Any]] | None
    tool_call_id: str | None


History = list[HistoryItem]


@dataclass
class StepOutput:
    query: list[dict[str, Any]] = field(default_factory=list)
    thought: str = ""
    action: str = ""
    output: str = ""
    observation: str = ""
    execution_time: float = 0.0
    done: bool = False
    exit_status: str | None = None
    submission: str | None = None
    state: dict[str, str] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_ids: list[str] | None = None
    extra_info: dict[str, Any] = field(default_factory=dict)
    phase: str = ""
    agent_role: str = "coordinator"
    verification_passed: bool | None = None

    def to_template_format_dict(self) -> dict[str, Any]:
        return {
            "thought": self.thought,
            "action": self.action,
            "output": self.output,
            "observation": self.observation,
            "execution_time": self.execution_time,
            "done": self.done,
            "exit_status": self.exit_status,
            "submission": self.submission,
            **self.state,
        }


class TrajectoryStep(TypedDict, total=False):
    action: str
    observation: str
    response: str
    state: dict[str, str]
    thought: str
    execution_time: float
    query: list[dict[str, Any]]
    extra_info: dict[str, Any]


Trajectory = list[TrajectoryStep]


class AgentInfo(TypedDict, total=False):
    model_stats: dict[str, float]
    exit_status: str | None
    submission: str | None
    review: dict[str, Any]
    edited_files: str
    vortex_version: str
    mode: str
    attachments: list[AttachmentInfo]
    colab_endpoint: str | None
    run_id: str | None
    verification: dict[str, Any]
    plugins_enabled: list[str]
    subagent_role: str


@dataclass
class AgentRunResult:
    info: AgentInfo
    trajectory: Trajectory
    history: History = field(default_factory=list)
