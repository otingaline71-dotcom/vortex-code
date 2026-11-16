"""Tool Bundle loader for VortexCode ACI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from vortexcode import REPO_ROOT
from vortexcode.tools.commands import Argument, Command


class Bundle(BaseModel):
    path: Path
    hidden_tools: list[str] = Field(default_factory=list)
    state_command: str | None = None
    commands: list[Command] = Field(default_factory=list)

    def model_post_init(self, __context: Any) -> None:
        if not self.path.is_absolute():
            self.path = (REPO_ROOT / self.path).resolve()
        config_file = self.path / "config.yaml"
        if config_file.exists():
            data = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
            self.state_command = data.get("state_command", self.state_command)
            tools_dict = data.get("tools", {})
            loaded_cmds: list[Command] = []
            for tool_name, tool_spec in tools_dict.items():
                if tool_name in self.hidden_tools:
                    continue
                args = [Argument(**a) for a in tool_spec.get("arguments", [])]
                loaded_cmds.append(
                    Command(
                        name=tool_name,
                        docstring=tool_spec.get("docstring", ""),
                        signature=tool_spec.get("signature"),
                        end_name=tool_spec.get("end_name"),
                        arguments=args,
                    )
                )
            self.commands = loaded_cmds
