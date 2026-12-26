"""Command-line interface for the Python OpenCode port.

Provenance: command structure adapted from OpenCode's CLI parser under the MIT
licence, https://github.com/sst/opencode, commit 7494995:

- packages/cli/src/index.ts
- packages/cli/src/framework/spec.ts
- packages/cli/src/framework/runtime.ts

The Python port uses argparse and the project's existing runtime instead of
Node/Bun and Effect.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .config import AgentConfig, ConfigError
from .loop import Agent
from .provider import MockProvider, OpenAICompatibleProvider, Provider, ProviderError
from .session import SessionStore
from .tools import build_default_registry
from .tools.registry import ToolResult


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent",
        description="Python port of the OpenCode agent loop and core tools",
    )
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="Run the agent on a prompt")
    run.add_argument("prompt", nargs="?", help="Task or question for the agent")
    run.add_argument("-p", "--prompt", dest="prompt_opt", help="Task or question for the agent")
    run.add_argument("--workspace", type=Path, default=None, help="Workspace directory (default: cwd)")
    run.add_argument("--model", default=None, help="Model ID (or AGENT_MODEL / OPENAI_MODEL)")
    run.add_argument("--base-url", default=None, help="OpenAI-compatible API base URL")
    run.add_argument("--api-key-env", default=None, help="Environment variable holding the API key")
    run.add_argument("--max-steps", type=int, default=None, help="Maximum agent steps")
    run.add_argument("--max-output-chars", type=int, default=None, help="Maximum tool output characters")
    run.add_argument("--timeout", type=float, default=None, help="Provider HTTP timeout in seconds")
    run.add_argument("--temperature", type=float, default=None, help="Sampling temperature")
    run.add_argument("--allow-external", action="store_true", help="Allow file tools outside the workspace")
    run.add_argument("--session", default=None, help="Resume or create this session ID")
    run.add_argument("--session-dir", type=Path, default=None, help="Directory for the sessions SQLite database")
    run.add_argument(
        "--provider",
        choices=["openai", "mock"],
        default="openai",
        help="Provider to use (mock is a deterministic offline smoke provider only)",
    )
    run.add_argument("--verbose", action="store_true", help="Print tool trace and session info to stderr")

    tools = sub.add_parser("tools", help="Inspect registered tools")
    tools.add_argument("action", nargs="?", default="list", choices=["list"])

    sessions = sub.add_parser("sessions", help="Inspect stored sessions")
    sessions.add_argument("action", nargs="?", default="list", choices=["list"])
    sessions.add_argument("--session-dir", type=Path, default=None, help="Directory for the sessions SQLite database")

    config = sub.add_parser("config", help="Print resolved configuration with secrets redacted")
    config.add_argument("--workspace", type=Path, default=None)
    config.add_argument("--model", default=None)
    config.add_argument("--base-url", default=None)
    config.add_argument("--api-key-env", default=None)
    config.add_argument("--session-dir", type=Path, default=None)

    return parser


def _config_from_args(args: argparse.Namespace) -> AgentConfig:
    kwargs: dict[str, Any] = {
        "workspace": getattr(args, "workspace", None),
        "model": getattr(args, "model", None),
        "base_url": getattr(args, "base_url", None),
        "api_key_env": getattr(args, "api_key_env", None),
    }
    if hasattr(args, "session_dir") and args.session_dir is not None:
        kwargs["session_dir"] = args.session_dir
    if getattr(args, "max_steps", None) is not None:
        kwargs["max_steps"] = args.max_steps
    if getattr(args, "max_output_chars", None) is not None:
        kwargs["max_output_chars"] = args.max_output_chars
    if getattr(args, "timeout", None) is not None:
        kwargs["timeout"] = args.timeout
    if getattr(args, "allow_external", False):
        kwargs["allow_external_paths"] = True
    config = AgentConfig.from_env(**kwargs)
    if getattr(args, "temperature", None) is not None:
        config.temperature = float(args.temperature)
    return config


def _make_provider(provider_name: str, config: AgentConfig) -> Provider:
    if provider_name == "mock":
        return MockProvider()
    if not config.model:
        raise ConfigError(
            "Model is not set. Pass --model or set AGENT_MODEL / OPENAI_MODEL / OPENCODE_MODEL."
        )
    if not config.api_key:
        env_hint = config.api_key_env or "AGENT_API_KEY, OPENAI_API_KEY, OPENROUTER_API_KEY, DEEPSEEK_API_KEY, GROQ_API_KEY"
        raise ConfigError(
            f"API key is not set ({env_hint}). Keys are read only from environment variables."
        )
    return OpenAICompatibleProvider(
        api_key=config.api_key,
        base_url=config.base_url,
        model=config.model,
        timeout=config.timeout,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
    )


def _run_command(args: argparse.Namespace) -> int:
    prompt = args.prompt_opt if args.prompt_opt is not None else args.prompt
    if not prompt or not prompt.strip():
        raise ConfigError("Prompt is required. Pass a positional prompt or -p/--prompt.")

    config = _config_from_args(args)
    provider = _make_provider(args.provider, config)
    registry = build_default_registry()
    store_path = config.session_dir / "sessions.db"
    store = SessionStore(store_path)
    try:
        agent = Agent(
            provider,
            registry,
            config,
            store=store,
            session_id=args.session,
        )

        def on_tool(name: str, arguments: str, result: ToolResult) -> None:
            if not args.verbose:
                return
            status = "error" if result.is_error else "ok"
            preview = result.output.replace("\n", " ")[:180]
            print(f"[tool] {name} [{status}] {preview}", file=sys.stderr)

        result = agent.run(prompt, on_tool=on_tool)
    finally:
        store.close()

    print(result.text)
    if args.verbose:
        print(
            f"[agent] session={result.session_id} steps={result.steps} stop={result.stop_reason}",
            file=sys.stderr,
        )
    return 0


def _tools_command(_args: argparse.Namespace) -> int:
    registry = build_default_registry()
    for item in registry.describe():
        print(f"{item['name']}: {item['description']}")
    return 0


def _sessions_command(args: argparse.Namespace) -> int:
    config = AgentConfig.from_env(session_dir=args.session_dir)
    store = SessionStore(config.session_dir / "sessions.db")
    try:
        sessions = store.list_sessions()
    finally:
        store.close()
    if not sessions:
        print("No sessions found")
        return 0
    for session in sessions:
        print(f"{session['id']}\t{session['title']}\t{session['updated_at']:.0f}")
    return 0


def _config_command(args: argparse.Namespace) -> int:
    config = _config_from_args(args)
    print(json.dumps(config.redacted(), ensure_ascii=False, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] not in {"run", "tools", "sessions", "config", "-h", "--help"}:
        raw.insert(0, "run")
    parser = build_parser()
    args = parser.parse_args(raw)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        if args.command == "run":
            return _run_command(args)
        if args.command == "tools":
            return _tools_command(args)
        if args.command == "sessions":
            return _sessions_command(args)
        if args.command == "config":
            return _config_command(args)
    except (ConfigError, ProviderError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    parser.print_help()
    return 1
