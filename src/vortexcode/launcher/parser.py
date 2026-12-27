"""Argument parser for the VortexCode launcher CLI."""

from __future__ import annotations

import argparse
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vortexcode",
        description=(
            "VortexCode — OpenCode & EnIGMA Cybersecurity Agent Harness "
            "with Google Colab Bridge & Client Port"
        ),
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="shell",
        help="Режим выполнения: shell (по умолчанию), server, run, verify, setup, doctor, "
        "boot, sysinfo, fastfetch, solve, clean, reset, context, model, mcp, 3d, docker-test, plugins, или любая команда плагина "
        "(см. `vortex plugins list`)",
    )
    parser.add_argument("-p", "--prompt", type=str, default="", help="Task or problem statement for 'run' mode")
    parser.add_argument(
        "-m",
        "--mode",
        type=str,
        default="hybrid",
        choices=["hybrid", "cybersec", "swe", "audit", "coder", "docs", "math-lean"],
        help="Harness behavior profile (hybrid, cybersec, swe, audit, coder, docs, math-lean)",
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
    parser.add_argument(
        "--role",
        type=str,
        default=None,
        help="Subagent role for 'run' mode (architect, reviewer, debugger, tester, security)",
    )
    parser.add_argument(
        "--pipeline",
        type=str,
        default=None,
        help="Orchestration pipeline for 'run' mode (feature, bugfix, security_audit, review)",
    )
    parser.add_argument("--test-cmd", type=str, default=None, help="Custom test command for 'verify' mode")
    parser.add_argument(
        "--docker",
        action="store_true",
        help="For 'verify': run the clean Docker/Podman test gate (build, test in container, auto-cleanup)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Scan and preview without modifying files (for 'setup' mode)")
    parser.add_argument("--apply", action="store_true", help="Apply generated project configuration (for 'setup' mode)")
    parser.add_argument("--force", action="store_true", help="Overwrite existing project config/rules (for 'setup' mode)")
    parser.add_argument(
        "--lean",
        action="store_true",
        help="Print Lean 4 verification snippets for 'solve' mode (MATH-LEAN)",
    )
    parser.add_argument(
        "--os",
        type=str,
        default=None,
        help="Force an OS/logo for 'boot'/'sysinfo': linux, fedora, ubuntu, debian, "
        "arch, mint, windows, macos",
    )
    parser.add_argument(
        "--pick-os",
        action="store_true",
        help="Open the interactive OS/logo picker for 'boot'/'sysinfo'",
    )
    parser.add_argument(
        "--auto-os",
        action="store_true",
        help="Skip the interactive OS picker and auto-detect the OS",
    )
    parser.add_argument(
        "--legacy-ui",
        action="store_true",
        help="Use the classic prompt_toolkit shell instead of the Textual workspace",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Fast boot: skip the long animation (alias of --quick)",
    )
    return parser
