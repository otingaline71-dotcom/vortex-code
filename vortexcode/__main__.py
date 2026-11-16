"""
Main CLI Entrypoint for VortexCode (`python -m vortexcode`).

Subcommands / Modes:
- `shell` (default): Starts the Client Port Server + Interactive OpenCode/EnIGMA Terminal Shell
- `server`: Starts the standalone Client Port HTTP/WebSocket Server & Web UI Inspector
- `run`: Runs a single task from the command line with optional attachments and Colab URL
"""

from __future__ import annotations

import argparse
from pathlib import Path

from vortexcode.bridge.client_port_server import run_server
from vortexcode.run.run_shell import run_interactive_shell
from vortexcode.run.run_single import run_single_task


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="vortexcode",
        description="VortexCode — OpenCode & EnIGMA Cybersecurity Agent Harness with Google Colab Bridge & Client Port",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="shell",
        choices=["shell", "server", "run"],
        help="Execution mode: interactive 'shell' (default), standalone 'server', or single 'run'",
    )
    parser.add_argument("-p", "--prompt", type=str, default="", help="Task or problem statement for 'run' mode")
    parser.add_argument(
        "-m",
        "--mode",
        type=str,
        default="hybrid",
        choices=["hybrid", "cybersec", "swe", "audit"],
        help="Harness behavior profile (hybrid, cybersec, swe, audit)",
    )
    parser.add_argument("-w", "--workspace", type=Path, default=Path("."), help="Target workspace directory")
    parser.add_argument("--port", type=int, default=8765, help="Local Client Port for incoming requests & Colab bridge")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Bind host for Client Port server")
    parser.add_argument("--colab-url", type=str, default=None, help="Google Colab tunnel URL or local Ollama URL")
    parser.add_argument("--model", type=str, default=None, help="Model name on Google Colab / Ollama")
    parser.add_argument(
        "-a",
        "--attach",
        action="append",
        default=[],
        help="Attach file, image, binary, archive, directory, or URL (can be passed multiple times)",
    )
    parser.add_argument("--max-steps", type=int, default=20, help="Maximum agent steps")

    args = parser.parse_args()

    if args.command == "server":
        print(f"⚡ Starting VortexCode Client Port Server & Web UI at http://{args.host}:{args.port} ...")
        run_server(host=args.host, port=args.port, workspace_dir=args.workspace)
    elif args.command == "run":
        if not args.prompt:
            parser.error("In 'run' mode, please provide a task via -p / --prompt")
        run_single_task(
            args.prompt,
            mode=args.mode,
            workspace_dir=args.workspace,
            attachments=args.attach,
            colab_url=args.colab_url,
            model_name=args.model,
            max_steps=args.max_steps,
        )
    else:
        run_interactive_shell(
            workspace_dir=args.workspace,
            port=args.port,
            initial_mode=args.mode,
            colab_url=args.colab_url,
            model_name=args.model,
            attachments=args.attach,
        )


if __name__ == "__main__":
    main()
