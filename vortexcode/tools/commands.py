"""Command and Argument definitions for the VortexCode Agent-Computer Interface (ACI)."""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field


class Argument(BaseModel):
    name: str
    type: str = "string"
    description: str = ""
    required: bool = True
    enum: list[str] | None = None
    argument_format: str = "{{value}}"


class Command(BaseModel):
    name: str
    docstring: str = ""
    signature: str | None = None
    end_name: str | None = None
    arguments: list[Argument] = Field(default_factory=list)
    invoke_format: str | None = None

    @property
    def usage_signature(self) -> str:
        if self.signature:
            return self.signature
        parts = [self.name]
        for arg in self.arguments:
            if arg.required:
                parts.append(f"<{arg.name}>")
            else:
                parts.append(f"[<{arg.name}>]")
        return " ".join(parts)

    def get_function_calling_tool(self) -> dict[str, Any]:
        properties: dict[str, Any] = {}
        required: list[str] = []
        for arg in self.arguments:
            prop: dict[str, Any] = {
                "type": arg.type,
                "description": arg.description,
            }
            if arg.enum:
                prop["enum"] = arg.enum
            properties[arg.name] = prop
            if arg.required:
                required.append(arg.name)

        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.docstring,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }


BASH_COMMAND = Command(
    name="bash",
    docstring="Execute a shell/terminal command in the workspace environment (supports bash/powershell/cmd commands).",
    signature="bash <command>",
    arguments=[
        Argument(
            name="command",
            type="string",
            description="The shell command to execute in the workspace.",
            required=True,
        )
    ],
)


def generate_command_docs(commands: list[Command], **env_vars: Any) -> str:
    docs: list[str] = []
    for cmd in commands:
        doc = f"### `{cmd.usage_signature}`\n"
        if cmd.docstring:
            doc += f"  {cmd.docstring}\n"
        if cmd.arguments:
            doc += "  Arguments:\n"
            for arg in cmd.arguments:
                req = "required" if arg.required else "optional"
                doc += f"    - `{arg.name}` ({arg.type}, {req}): {arg.description}\n"
        docs.append(doc)
    return "\n".join(docs)
