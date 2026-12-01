"""
ToolConfig, ToolFilterConfig, and ToolHandler for VortexCode.

Mirrors SWE-agent's tool harness while providing native cross-platform ACI tool
dispatch (file viewing, linting edits, filemap AST, cybersecurity analysis,
interactive sessions, attachments, and shell execution).
"""

from __future__ import annotations

import os
import re
from functools import cached_property
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from typing_extensions import Self

from vortexcode.tools.bundle import Bundle
from vortexcode.tools.commands import BASH_COMMAND, Command, generate_command_docs
from vortexcode.tools.parsing import (
    FunctionCallingParser,
    JsonParser,
    ParseFunction,
    ThoughtActionParser,
)


def _default_env_variables() -> dict[str, Any]:
    """Cross-platform pager/terminal environment (``more`` on Windows, ``cat`` elsewhere)."""
    pager = "more" if os.name == "nt" else "cat"
    return {
        "WINDOW": 100,
        "OVERLAP": 2,
        "PAGER": pager,
        "MANPAGER": pager,
        "GIT_PAGER": pager,
        "PIP_PROGRESS_BAR": "off",
        "TQDM_DISABLE": "1",
    }


class ToolFilterConfig(BaseModel):
    """Filter out commands that hang or break non-interactive agent execution."""

    blocklist_error_template: str = (
        "Operation '{{action}}' is blocked because interactive terminal programs are not supported directly. "
        "For interactive network/binary targets in CyberSec mode, use `session_open`, `session_send`, and `session_read`."
    )

    blocklist: list[str] = [
        "vim",
        "vi",
        "emacs",
        "nano",
        "nohup",
        "less",
        "more",
        "tail -f",
    ]

    blocklist_standalone: list[str] = [
        "python",
        "python3",
        "ipython",
        "bash",
        "sh",
        "powershell",
        "cmd",
        "/bin/bash",
        "/bin/sh",
        "gdb",
        "su",
    ]

    block_unless_regex: dict[str, str] = {
        "radare2": r"\b(?:radare2|r2)\b.*\s+-c\s+.*",
        "r2": r"\b(?:radare2|r2)\b.*\s+-c\s+.*",
        "gdb": r"\b(?:gdb)\b.*\s+-batch\s+.*",
    }


class ToolConfig(BaseModel):
    filter: ToolFilterConfig = Field(default_factory=ToolFilterConfig)
    bundles: list[Bundle] = Field(default_factory=list)
    propagate_env_variables: list[str] = Field(default_factory=list)
    env_variables: dict[str, Any] = Field(default_factory=_default_env_variables)
    registry_variables: dict[str, Any] = Field(default_factory=dict)
    submit_command: str = "submit"
    parse_function: ParseFunction = Field(default_factory=ThoughtActionParser)
    enable_bash_tool: bool = True
    format_error_template: str | None = None
    command_docs: str | None = None
    execution_timeout: int = 45
    total_execution_timeout: int = 1800
    max_consecutive_execution_timeouts: int = 3

    @cached_property
    def use_function_calling(self) -> bool:
        return isinstance(self.parse_function, FunctionCallingParser)

    @cached_property
    def commands(self) -> list[Command]:
        cmds: list[Command] = []
        seen: set[str] = set()
        if self.enable_bash_tool:
            cmds.append(BASH_COMMAND)
            seen.add(BASH_COMMAND.name)
        for bundle in self.bundles:
            for cmd in bundle.commands:
                if cmd.name not in seen:
                    cmds.append(cmd)
                    seen.add(cmd.name)
        return cmds

    @cached_property
    def tools(self) -> list[dict[str, Any]]:
        return [c.get_function_calling_tool() for c in self.commands]

    def model_post_init(self, __context: Any) -> None:
        _ = self.commands
        _ = self.tools
        if self.command_docs is None:
            self.command_docs = generate_command_docs(self.commands, **self.env_variables)
        if self.format_error_template is None:
            self.format_error_template = self.parse_function.format_error_template


class ToolHandler:
    """Manages tool parsing, safety filtering, and state extraction."""

    def __init__(self, config: ToolConfig):
        self.config = config.model_copy(deep=True)
        self.mock_state: dict[str, str] | None = None

    @classmethod
    def from_config(cls, config: ToolConfig) -> Self:
        return cls(config)

    def should_block_action(self, action: str) -> bool:
        action = action.strip()
        if not action:
            return False
        if action in self.config.filter.blocklist_standalone:
            return True
        for blocked in self.config.filter.blocklist:
            if action.startswith(blocked + " ") or action == blocked:
                return True
        first_word = action.split()[0]
        if first_word in self.config.filter.block_unless_regex:
            pattern = self.config.filter.block_unless_regex[first_word]
            if not re.search(pattern, action):
                return True
        return False

    def parse_actions(self, output: dict[str, Any], strict: bool = False) -> tuple[str, str]:
        return self.config.parse_function(output, self.config.commands, strict=strict)
