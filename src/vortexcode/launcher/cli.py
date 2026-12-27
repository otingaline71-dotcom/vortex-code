"""Thin CLI dispatcher for VortexCode.

The dispatcher only parses arguments, selects a command, and delegates to
launcher services or command modules. Runtime logic lives elsewhere.
"""

from __future__ import annotations

import sys

from vortexcode.nlp import classify
from vortexcode.plugin_system import get_root_plugin_manager, load_root_plugins
from vortexcode.run.run_single import run_single_task

from .bootstrap import ServiceLauncher
from .commands import (
    cmd_doctor,
    cmd_docker_gate,
    cmd_mcp,
    cmd_nlp,
    cmd_plugins,
    cmd_setup,
    cmd_solve,
    cmd_clean,
    cmd_context,
    cmd_model,
    cmd_update,
    cmd_verify,
    run_builtin_command,
)
from .options import LaunchOptions
from .parser import build_parser
from .registration import maybe_open_registration_site

_BUILTIN_COMMANDS = {
    "shell",
    "server",
    "run",
    "verify",
    "setup",
    "doctor",
    "plugins",
    "update",
    "nlp",
    "boot",
    "sysinfo",
    "fastfetch",
    "solve",
    "equations",
    "clean",
    "reset",
    "wipe",
    "context",
    "model",
    "mcp",
    "3d",
    "docker-test",
}


def _load_plugins() -> None:
    try:
        loaded = load_root_plugins()
        if loaded:
            print(f"[vortex plugins] загружено: {', '.join(loaded)}")
    except Exception as exc:
        print(f"[vortex plugin] ошибка сканирования плагинов: {exc}", file=sys.stderr)


def _dispatch_plugin_command(command: str, extras: list[str]) -> None:
    mgr = get_root_plugin_manager()
    out = mgr.dispatch_command(command, extras)
    if out is None:
        full_phrase = " ".join([command] + extras)
        nlp_name, conf, meta = classify(full_phrase)
        if nlp_name and conf > 0.0 and meta.get("command"):
            intent_cmd = meta["command"]
            if "{name}" in intent_cmd and extras:
                intent_cmd = intent_cmd.replace("{name}", extras[-1])
            print(
                f"[NLP] '{full_phrase}' -> намерение '{nlp_name}' ({conf:.0%}), "
                f"команда: {intent_cmd}"
            )
            sys.exit(run_builtin_command(intent_cmd, [], mgr))
        print(f"Неизвестная команда: {command}", file=sys.stderr)
        print("Смотрите доступные команды: vortex plugins list", file=sys.stderr)
        sys.exit(1)
    if out:
        print(out)
    sys.exit(0)


def main() -> None:
    parser = build_parser()
    args, extras = parser.parse_known_args()

    _load_plugins()

    if args.command not in _BUILTIN_COMMANDS:
        _dispatch_plugin_command(args.command, extras)

    if args.command == "server":
        maybe_open_registration_site()
        print(f"⚡ Starting VortexCode Client Port Server & Web UI at http://{args.host}:{args.port} ...")
        ServiceLauncher(LaunchOptions.from_args(args)).run_server_only()
    elif args.command == "verify":
        if getattr(args, "docker", False):
            sys.exit(cmd_docker_gate(["--workspace", str(args.workspace)]))
        sys.exit(cmd_verify(args.workspace, test_cmd=args.test_cmd))
    elif args.command == "setup":
        sys.exit(cmd_setup(args.workspace, dry_run=args.dry_run and not args.apply, force=args.force))
    elif args.command == "doctor":
        sys.exit(cmd_doctor(args.workspace))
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
            role=args.role,
            pipeline=args.pipeline,
        )
    elif args.command == "plugins":
        sys.exit(cmd_plugins(extras))
    elif args.command == "update":
        mgr = get_root_plugin_manager()
        check_only = any(str(extra).lower() in ("check", "--check", "status") for extra in extras)
        sys.exit(cmd_update(mgr, check_only=check_only))
    elif args.command == "nlp":
        sys.exit(cmd_nlp(extras))
    elif args.command == "clean":
        sys.exit(cmd_clean(extras))
    elif args.command == "model":
        sys.exit(cmd_model(extras))
    elif args.command == "mcp":
        sys.exit(cmd_mcp(extras))
    elif args.command == "context":
        sys.exit(cmd_context(extras))
    elif args.command == "3d":
        from vortexcode.three_d.cli import run_3d_cli

        sys.exit(run_3d_cli(extras, workspace_dir=args.workspace, port=args.port))
    elif args.command == "docker-test":
        sys.exit(cmd_docker_gate(extras))
    elif args.command in ("reset", "wipe"):
        if "--yes" not in {a.lower() for a in extras}:
            print("VortexCode reset: это удалит состояние, модели и проекты.")
            print("Добавьте --yes для реального удаления: vortex reset --yes")
        sys.exit(cmd_clean(extras, full_reset=True))
    elif args.command in ("boot", "sysinfo", "fastfetch"):
        from vortexcode.launcher.boot import run_harness_boot, run_sysinfo

        quick = getattr(args, "fast", False) or any(
            str(extra).lower() in ("quick", "--quick", "--fast") for extra in extras
        )
        pick_os = (
            True
            if getattr(args, "pick_os", False)
            else (False if getattr(args, "auto_os", False) else None)
        )
        if args.command == "sysinfo":
            run_sysinfo(
                port=args.port,
                colab_url=args.colab_url,
                mode=args.mode,
                workspace=args.workspace,
                os_override=getattr(args, "os", None),
                pick_os=pick_os,
            )
        else:
            run_harness_boot(
                port=args.port,
                colab_url=args.colab_url,
                mode=args.mode,
                workspace=args.workspace,
                quick=True if quick else None,
                force=not quick,
                show_card=True,
                os_override=getattr(args, "os", None),
                pick_os=pick_os,
            )
        sys.exit(0)
    elif args.command in ("solve", "equations"):
        sys.exit(cmd_solve(extras, include_lean=args.lean))
    else:
        maybe_open_registration_site()
        ServiceLauncher(LaunchOptions.from_args(args)).run_full_service()
