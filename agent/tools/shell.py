"""`shell` tool: execute a command in the workspace.

Provenance: input schema, timeout defaults and background/truncation behaviour
adapted from https://github.com/sst/opencode (MIT licence, commit 7494995)
`packages/core/src/tool/plugin/shell.ts`.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .registry import (
    Tool,
    ToolContext,
    ToolFailure,
    ToolResult,
    optional_bool,
    optional_int,
    optional_string,
    require_string,
)

DEFAULT_TIMEOUT_MS = 2 * 60 * 1000
MAX_TIMEOUT_MS = 10 * 60 * 1000


def _tail_and_file(output: str, max_chars: int) -> tuple[str, str | None]:
    if len(output) <= max_chars:
        return output, None
    output_dir = Path(tempfile.gettempdir()) / "opencode-agent-output"
    output_dir.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="shell-", suffix=".log", dir=output_dir, delete=False
    )
    try:
        handle.write(output)
        path = handle.name
    finally:
        handle.close()
    tail = output[-max_chars:]
    return (
        f"[output truncated; full output saved to {path}]\n{tail}",
        path,
    )


def _shell(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    command = require_string(args, "command")
    workdir_raw = optional_string(args, "workdir")
    timeout_ms = optional_int(args, "timeout", default=DEFAULT_TIMEOUT_MS, minimum=1) or DEFAULT_TIMEOUT_MS
    timeout_ms = min(timeout_ms, MAX_TIMEOUT_MS)
    background = optional_bool(args, "background", default=False)

    workdir = ctx.resolve_path(workdir_raw) if workdir_raw else ctx.workspace
    if not workdir.exists():
        raise ToolFailure(f"Working directory not found: {workdir_raw}")
    if not workdir.is_dir():
        raise ToolFailure(f"Working directory is not a directory: {workdir_raw}")

    if background:
        output_dir = Path(tempfile.gettempdir()) / "opencode-agent-output"
        output_dir.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="bg-shell-", suffix=".log", dir=output_dir, delete=False
        )
        try:
            process = subprocess.Popen(
                command,
                shell=True,
                cwd=str(workdir),
                stdout=handle,
                stderr=subprocess.STDOUT,
                env=os.environ.copy(),
            )
        except OSError as exc:
            handle.close()
            raise ToolFailure(f"Unable to start background command: {exc}") from exc
        ctx.background[process.pid] = {"process": process, "output": handle.name}
        return ToolResult(
            f"Started background command (pid {process.pid}). Output file: {handle.name}",
            metadata={"pid": process.pid, "output_path": handle.name, "background": True},
        )

    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            shell=True,
            cwd=str(workdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_ms / 1000.0,
            env=os.environ.copy(),
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - started
        raw_output = exc.stdout
        if isinstance(raw_output, bytes):
            raw_output = raw_output.decode("utf-8", errors="replace")
        output = raw_output or ""
        output, full_path = _tail_and_file(output, ctx.max_output_chars)
        body = (
            f"exitCode: null\nsignal: timeout\nwallTimeSeconds: {elapsed:.2f}\n"
            f"output:\n{output}"
        )
        return ToolResult(
            body,
            metadata={
                "exit_code": None,
                "signal": "timeout",
                "wall_time_seconds": elapsed,
                "full_output_path": full_path,
            },
        )
    except OSError as exc:
        raise ToolFailure(f"Unable to execute command: {exc}") from exc

    elapsed = time.monotonic() - started
    output, full_path = _tail_and_file(completed.stdout or "", ctx.max_output_chars)
    body = (
        f"exitCode: {completed.returncode}\nwallTimeSeconds: {elapsed:.2f}\n"
        f"output:\n{output}"
    )
    return ToolResult(
        body,
        metadata={
            "exit_code": completed.returncode,
            "wall_time_seconds": round(elapsed, 3),
            "full_output_path": full_path,
        },
    )


def build_tool() -> Tool:
    return Tool(
        name="shell",
        aliases=("bash",),
        description=(
            "Execute a shell command in the workspace. Commands still running after their "
            "timeout move to the background or return a timeout result. Use background=true "
            "for long-running servers/builds; background commands return immediately and "
            "notify results via the returned output file."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command string to execute"},
                "workdir": {
                    "type": "string",
                    "description": (
                        "Working directory to execute the command in. Defaults to the current "
                        "workspace. When possible, avoid changing directories in the command "
                        "and set the working directory here instead."
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "Optional timeout in milliseconds. Defaults to 120000 and is capped at "
                        "600000 (10 minutes)."
                    ),
                },
                "background": {
                    "type": "boolean",
                    "description": (
                        "Run the command in the background and return immediately (useful for "
                        "dev servers and long-running builds)."
                    ),
                },
            },
            "required": ["command"],
        },
        handler=_shell,
    )
