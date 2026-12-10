"""Built-in CLI commands used by the VortexCode launcher."""

from __future__ import annotations

import sys
from pathlib import Path

from vortexcode.nlp import classify
from vortexcode.plugin_system import get_root_plugin_manager


def cmd_verify(workspace_dir: Path, test_cmd: str | None = None) -> int:
    from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv

    ws = workspace_dir.resolve()
    env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
    env.start()
    try:
        report = env.harness.verify_workspace(ws, run_tests=True, custom_test_cmd=test_cmd)
        print(report.format_report())
        return 0 if report.passed else 1
    finally:
        env.close()


def cmd_setup(workspace_dir: Path, dry_run: bool = False, force: bool = False) -> int:
    from vortexcode.plugins.project_setup import ProjectAutoConfigurator

    ws = workspace_dir.resolve()
    cfg = ProjectAutoConfigurator()
    profile = cfg.scan(ws)
    print(f"=== 🧭 VortexCode Project Auto-Setup ({profile.project_name}) ===")
    print(f"Workspace       : {profile.workspace}")
    print(f"Languages       : {', '.join(profile.languages) or 'none'}")
    print(f"Frameworks      : {', '.join(profile.frameworks) or 'none'}")
    print(f"Package Managers: {', '.join(profile.package_managers) or 'none'}")
    print(f"Test Runners    : {', '.join(profile.test_runners) or 'none'}")
    print(f"Linters         : {', '.join(profile.linters) or 'none'}")
    print(f"Git / Docker/ CI: {profile.has_git} / {profile.has_docker} / {profile.has_ci}")
    print(f"Rec. Subagents  : {', '.join(profile.recommended_subagents)}")
    print(f"Rec. Plugins    : {', '.join(profile.recommended_plugins)}")
    if dry_run:
        print("\n[dry-run] No files written. Preview of PROJECT_RULES.md:")
        print(cfg.generate_rules_markdown(profile))
        return 0
    res = cfg.apply_setup(ws, overwrite=force)
    print(f"\nWritten : {res['written']}")
    print(f"Skipped : {res['skipped']}")
    return 0


def cmd_doctor(workspace_dir: Path) -> int:
    from vortexcode.bridge.free_llm_router import get_free_router
    from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
    from vortexcode.plugins.web_reach import WebReachEngine

    ws = workspace_dir.resolve()
    env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
    env.start()
    try:
        print("=== ⚡ VortexCode System Doctor ===")
        print(f"Workspace: {ws}")
        print("\n[Plugins]")
        for p in env.plugin_manager.list_plugins():
            st = "ON" if p["enabled"] else "OFF"
            print(f"  - {p['name']} [{st}] ({p['source_reference']}) cmds={','.join(p['commands'])}")

        diag = get_free_router().get_diagnostics()
        print(
            f"\n[LLM Router] strategy={diag['strategy']} | preferred={diag['preferred_model']} | "
            f"active={diag['active_nodes']}/{diag['total_nodes']} | cooldown={diag['cooldown_nodes']}"
        )

        mem = env.memory.get_memory_dashboard_state()
        counts = (mem.get("persistent") or {}).get("counts") or {}
        print(
            f"\n[Memory] chat=#{mem.get('chat_num')} '{mem.get('chat_title')}' | "
            f"observations={counts.get('observations', 0)} decisions={counts.get('decisions', 0)} "
            f"file_changes={counts.get('file_changes', 0)} edges={counts.get('graph_edges', 0)}"
        )

        reach = WebReachEngine(ws, env.plugins_settings.web_reach).doctor(probe_network=False)
        print("\n[Agent-Reach]")
        for ch in reach["channels"]:
            print(f"  - {ch['channel']}: {ch['status']} ({ch['backend']})")
        return 0
    finally:
        env.close()


def cmd_solve(argv: list[str], include_lean: bool = False) -> int:
    """CLI: vortex solve <file.txt|-> — решить уравнения из текстового файла."""
    from vortexcode.equations import (
        EquationError,
        format_report,
        solve_file,
        solve_text,
    )

    if argv and argv[0] in ("-h", "--help"):
        print("Использование: vortex solve <файл.txt|->  [--lean]")
        print("Формат: одно уравнение в строке, системы через ';', комментарии # или //.")
        print("Пример:  x^2 - 5*x + 6 = 0")
        print("         x + y = 3; x - y = 1")
        return 0

    source = argv[0] if argv else "equations.txt"
    try:
        if source == "-":
            results = solve_text(sys.stdin.read(), include_lean=include_lean)
        else:
            path = Path(source).expanduser()
            if not path.is_file():
                print(f"[solve] файл не найден: {path}", file=sys.stderr)
                print(
                    "Создайте equations.txt с уравнениями (по одному в строке) "
                    "или передайте путь: vortex solve <файл.txt>",
                    file=sys.stderr,
                )
                return 2
            results = solve_file(path, include_lean=include_lean)
    except EquationError as exc:
        print(f"[solve] ошибка: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"[solve] не удалось прочитать файл: {exc}", file=sys.stderr)
        return 2

    print(format_report(results, include_lean=include_lean))
    return 0 if all(result.status != "error" for result in results) else 1


def cmd_plugins(argv: list[str]) -> int:
    """CLI: vortex plugins list | reload | enable <имя> | disable <имя>."""
    mgr = get_root_plugin_manager()

    if not argv or argv[0] == "list":
        plugins = mgr.list_plugins()
        if not plugins:
            print(
                "Плагины не найдены. Ожидается директория plugins/ в корне проекта "
                "(или plugins/ рядом с текущей директорией)."
            )
            return 0
        print(f"{'Имя':<20} {'Статус':<8} {'Команды'}")
        print("-" * 60)
        for p in plugins:
            st = "ON" if p["enabled"] else "OFF"
            print(f"{p['name']:<20} {st:<8} {','.join(p['commands']) or '-'}")
            if p["description"]:
                print(f"    {p['description']}")
            if p["hooks"]:
                print(f"    хуки: {', '.join(p['hooks'])}")
        return 0

    if argv[0] == "reload":
        loaded = mgr.reload()
        print(f"Перезагружено плагинов: {len(loaded)} — {', '.join(loaded) or 'нет'}")
        return 0

    if argv[0] in ("enable", "disable") and len(argv) >= 2:
        ok = mgr.set_enabled(argv[1], argv[0] == "enable")
        if not ok:
            print(f"Плагин '{argv[1]}' не найден.")
            return 1
        print(f"Плагин '{argv[1]}' {'включён' if argv[0] == 'enable' else 'отключён'}.")
        return 0

    if argv[0] == "update":
        return cmd_update(mgr)

    print("Использование: vortex plugins list | reload | enable <имя> | disable <имя> | update")
    return 1


def cmd_nlp(argv: list[str]) -> int:
    """CLI: vortex nlp <фраза> — классифицировать намерение и выполнить команду."""
    if not argv:
        print("Использование: vortex nlp <фраза>")
        print("Пример: vortex nlp создай проект ev3 demo")
        return 1
    phrase = " ".join(argv)
    name, conf, meta = classify(phrase)
    if not name:
        print(f"[NLP] '{phrase}' -> намерение не определено")
        return 0
    print(f"[NLP] '{phrase}' -> намерение '{name}' ({conf:.0%})")
    if meta.get("command"):
        mgr = get_root_plugin_manager()
        intent_cmd = meta["command"]
        project_name = argv[-1] if argv else ""
        if "{name}" in intent_cmd and project_name:
            intent_cmd = intent_cmd.replace("{name}", project_name)
        print(f"      Команда: {intent_cmd}")
        print(f"      Пример: {meta['example']}")
        sys.exit(run_builtin_command(intent_cmd, [], mgr))
    return 0


def cmd_update(mgr, check_only: bool = False) -> int:
    """Обновление кода vortex: git pull + переустановка пакета + перезагрузка плагинов."""
    from vortexcode.tools.self_update import format_update_report, run_self_update

    if check_only:
        print("🔎 Проверка обновлений vortex...")
    else:
        print("🔄 Обновление vortex...")

    report = run_self_update(env=None, check_only=check_only)
    print(format_update_report(report))

    if not check_only:
        try:
            loaded = mgr.reload()
            print(f"✅ Пользовательские плагины перезагружены: {', '.join(loaded) or 'нет'}")
        except Exception as exc:
            print(f"⚠️ Ошибка перезагрузки пользовательских плагинов: {exc}")

    return 0 if report.ok else 1


def run_builtin_command(intent_cmd: str, extras: list[str], mgr) -> int:
    """Выполнить команду, определённую намерением NLP."""
    parts = intent_cmd.split()
    cmd = parts[0]
    rest = parts[1:]

    if cmd == "update":
        return cmd_update(mgr)
    if cmd == "plugins":
        return cmd_plugins([rest[0]] if rest else ["list"])
    plugin_args = rest + extras
    out = mgr.dispatch_command(cmd, plugin_args)
    if out is None:
        print(f"Не удалось выполнить команду плагина: {intent_cmd}", file=sys.stderr)
        return 1
    if out:
        print(out)
    return 0


def cmd_clean(argv: list[str], full_reset: bool = False) -> int:
    """Remove VortexCode caches, state, models/projects or the local venv."""
    import sys

    from vortexcode.tools.cleanup import clean_vortex

    args = {a.lower() for a in argv}
    include_all = full_reset or "--all" in args
    include_models = "--models" in args or include_all
    include_projects = "--projects" in args or include_all
    include_venv = "--venv" in args
    dry_run = "--yes" not in args
    report = clean_vortex(
        include_all=include_all,
        include_models=include_models,
        include_projects=include_projects,
        include_venv=include_venv,
        dry_run=dry_run,
    )
    mode = "DRY-RUN (добавьте --yes, чтобы удалить)" if dry_run else "УДАЛЕНО"
    print(f"VortexCode clean: {mode}")
    for item in report.items:
        if not item.exists:
            continue
        mark = "🗑" if not dry_run else "•"
        print(f"  {mark} {item.path}  ({item.bytes / 1024**2:.1f} МБ) — {item.reason}")
    if report.errors:
        for error in report.errors:
            print(f"  ❌ {error}", file=sys.stderr)
        return 1
    if dry_run:
        print(f"Будет удалено: {report.total_bytes / 1024**2:.1f} МБ. Повторите с --yes.")
    else:
        print(f"Освобождено: {report.total_bytes / 1024**2:.1f} МБ. Удалено элементов: {len(report.removed)}.")
    return 0


def cmd_context(argv: list[str]) -> int:
    """Open the single Tkinter window and copy opened files to Desktop/VortexContext."""
    from pathlib import Path

    from vortexcode.desktop.editor import context_root, run_editor

    path = Path(argv[0]).expanduser() if argv else Path.cwd()
    file = argv[1] if len(argv) > 1 else None
    code = run_editor(path, file)
    if code == 0:
        print(f"Контекст: {context_root() / path.name}")
    return code


def cmd_repo(argv: list[str]) -> int:
    from pathlib import Path

    from vortexcode.desktop.editor import launch_editor
    from vortexcode.repos.service import (
        clone_repo,
        install_dependencies,
        open_folder,
        pull_repo,
        repo_status,
        run_tests,
        scan_context,
    )

    action = (argv[0] if argv else "list").lower()
    args = argv[1:]
    branch = ""
    if "--branch" in args:
        try:
            branch = args[args.index("--branch") + 1]
        except (ValueError, IndexError):
            branch = ""
        args = [a for i, a in enumerate(args) if a != "--branch" and (i == 0 or args[i - 1] != "--branch")]
    flags = {a for a in args if a.startswith("--")}
    positional = [a for a in args if not a.startswith("--")]
    try:
        if action == "clone":
            if not positional:
                print("Использование: vortex repo clone https://github.com/owner/repo [папка]")
                return 2
            name = positional[1] if len(positional) > 1 else None
            info = clone_repo(positional[0], name=name or None, branch=branch or None)
            context = scan_context(info.path)
            print(f"✅ Клонирован: {info.name}")
            print(f"   Путь: {info.path}")
            print(f"   Ветка: {info.branch or '—'} · файлов: {len(info.files)}")
            print(f"   Контекст: {len(context['files'])} файлов → {Path(info.path) / '.vortex_context.json'}")
            if "--open" in flags:
                open_folder(info.path)
            if "--editor" in flags:
                proc = launch_editor(info.path)
                print("   Редактор: запущен" if proc else "   Редактор уже открыт")
            return 0
        if not positional:
            print("Использование: vortex repo <status|pull|files|install|test|context|open|editor> <папка>")
            return 2
        path = positional[0]
        if action == "status":
            info = repo_status(path)
            print(f"📦 {info.name} · ветка {info.branch or '—'} · файлов {len(info.files)}")
            print(f"   {info.path}")
        elif action == "files":
            info = repo_status(path)
            for item in info.files[:200]:
                print(item)
            print(f"Всего: {len(info.files)}")
        elif action == "pull":
            print(pull_repo(path))
        elif action == "install":
            print(install_dependencies(path))
        elif action == "test":
            print(run_tests(path))
        elif action == "context":
            context = scan_context(path)
            print(f"✅ Контекст обновлён: {len(context['files'])} файлов")
        elif action == "open":
            print("Открыто." if open_folder(path) else "Не удалось открыть папку.")
        elif action == "editor":
            proc = launch_editor(path)
            print("Редактор запущен." if proc else "Окно редактора уже открыто.")
        else:
            print("Команды: clone|status|files|pull|install|test|context|open|editor")
            return 2
        return 0
    except Exception as exc:
        print(f"❌ {exc}")
        return 1


def cmd_model(argv: list[str]) -> int:
    """List/select models and manage providers from one CLI utility."""
    from vortexcode.model_center import get_center

    as_json = "--json" in argv
    clean = [a for a in argv if a != "--json"]
    action = clean[0].lower() if clean else "menu"
    center = get_center()
    models = center.registry.list()
    active = center.registry.active_model_id

    if action in ("keys", "key-list"):
        builtin = center.key_manager.list_masked()
        print("Бесплатные API-провайдеры:")
        for name, info in sorted(builtin.items()):
            print(f"  {name:<14} {'✅ ' + info['masked'] if info['present'] else '—'}")
        print("\nСвои провайдеры:")
        for row in center.custom_providers():
            print(f"  {row['id']:<14} {row['name']} / {row['model']}  {'✅ ' + row['key_masked'] if row['has_key'] else 'без ключа'}")
        print("\nУдалить ключ: vortex model delete-key <provider>")
        print("Удалить своего провайдера: vortex model remove-provider <id>")
        return 0

    if action in ("set-key", "key-set"):
        if len(clean) < 2:
            print("Использование: vortex model set-key <provider|id>")
            return 2
        target = " ".join(clean[1:]).strip()
        import getpass

        try:
            key = getpass.getpass(f"API-ключ для {target}: ").strip()
            custom = next((p for p in center.custom_providers() if p["id"] == target or p["name"].lower() == target.lower()), None)
            if custom:
                result = center.set_custom_provider_key(custom["id"], key)
                test = result.get("test") or {}
                print("✅ Ключ сохранён, провайдер работает." if test.get("ok") else f"⚠️ Ключ сохранён, тест: {test.get('error')}")
                return 0
            result = center.save_cloud_key(target, key)
            print("✅ Ключ проверен и сохранён." if result.get("ok") else f"❌ {result.get('error')}")
            return 0 if result.get("ok") else 1
        except Exception as exc:
            print(f"❌ {exc}")
            return 1

    if action in ("delete-key", "del-key", "remove-key"):
        if len(clean) < 2:
            print("Использование: vortex model delete-key <provider>")
            return 2
        target = " ".join(clean[1:]).strip()
        custom = next((p for p in center.custom_providers() if p["id"] == target or p["name"].lower() == target.lower()), None)
        if custom:
            result = center.remove_custom_provider(custom["id"])
            print("🗑 Свой провайдер и ключ удалены." if result.get("ok") else "Провайдер не найден.")
            return 0 if result.get("ok") else 1
        result = center.delete_cloud_key(target)
        print(f"🗑 API-ключ {target} удалён." if result.get("ok") else "Ключ не найден.")
        return 0 if result.get("ok") else 1

    if action in ("providers-list", "list-providers"):
        rows = center.custom_providers()
        if not rows:
            print("Свои провайдеры не добавлены.")
            return 0
        for row in rows:
            print(f"{row['id']}  {row['name']} / {row['model']}  {'✅ ' + row['key_masked'] if row['has_key'] else 'без ключа'}  {row['endpoint']}")
        return 0

    if action in ("remove-provider", "del-provider"):
        if len(clean) < 2:
            print("Использование: vortex model remove-provider <id>")
            return 2
        result = center.remove_custom_provider(clean[1])
        print("🗑 Провайдер удалён и ключ очищен." if result.get("ok") else "Провайдер не найден.")
        return 0 if result.get("ok") else 1

    if action in ("provider", "providers", "add-provider", "provider-add"):
        try:
            name = input("Название провайдера: ").strip()
            base_url = input("Base URL (https://... или http://127.0.0.1:...): ").strip()
            model_id = input("ID модели: ").strip()
            import getpass

            key = getpass.getpass("API-ключ (Enter, если не нужен): ").strip()
            ctx_raw = input("Context window [32768]: ").strip()
            ctx = int(ctx_raw) if ctx_raw.isdigit() else 32768
            result = center.add_custom_provider(name, base_url, model_id, key, ctx, 4096)
            pid = result["provider"]["id"]
            print(f"✅ Провайдер добавлен: {pid}")
            test = center.test_custom_provider(pid)
            print("✅ Работает" if test.get("ok") else f"❌ {test.get('error')}")
            if test.get("ok"):
                print(f"Активировать: vortex model select custom:{pid}")
            return 0
        except Exception as exc:
            print(f"❌ {exc}")
            return 1

    if action in ("menu", "pick"):
        if not models:
            print("Реестр пуст. Добавь провайдера: vortex model provider")
            return 0
        print(f"{'#':<3} {'ID':<34} {'STATUS':<10} {'CTX':>7}  NAME")
        for index, model in enumerate(models, start=1):
            mark = "*" if model.id == active else " "
            print(f"{mark}{index:<2} {model.id:<34} {model.status:<10} {model.context_window:>7}  {model.name}")
        try:
            choice = input("\nМодель (номер/id, Enter — отмена, p — добавить провайдера): ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if not choice:
            return 0
        if choice.lower() in ("p", "provider", "провайдер"):
            return cmd_model(["provider"])
        if choice.isdigit():
            index = int(choice)
            if index < 1 or index > len(models):
                print("Номер вне диапазона.")
                return 2
            choice = models[index - 1].id
        try:
            result = center.set_active_model(choice)
            print(f"✅ Активная модель: {result['model']['name']} ({result['model']['id']})")
            return 0
        except Exception as exc:
            print(f"❌ {exc}")
            return 1
    if action in ("list", "ls"):
        if as_json:
            import json

            print(json.dumps({"active_model_id": active, "models": [m.public_dict() for m in models]}, ensure_ascii=False, indent=2))
            return 0
        if not models:
            print("Реестр пуст. Добавь модель: vortex model --help")
            return 0
        print(f"{'#':<3} {'ID':<34} {'STATUS':<10} {'CTX':>7}  NAME")
        for index, model in enumerate(models, start=1):
            mark = "*" if model.id == active else " "
            print(f"{mark}{index:<2} {model.id:<34} {model.status:<10} {model.context_window:>7}  {model.name}")
        print("\nВыбрать: vortex model select <номер|id>")
        return 0
    if action in ("current", "active"):
        model = center.registry.get_active()
        if as_json:
            import json

            print(json.dumps(model.public_dict() if model else {}, ensure_ascii=False, indent=2))
        else:
            print(model.id + " " + model.name if model else "Модель не выбрана.")
        return 0
    if action in ("select", "use", "set"):
        if len(clean) < 2:
            print("Использование: vortex model select <номер|id|имя>")
            return 2
        target = " ".join(clean[1:]).strip()
        if target.isdigit():
            index = int(target)
            if index < 1 or index > len(models):
                print("Номер модели вне диапазона.")
                return 2
            target = models[index - 1].id
        try:
            result = center.set_active_model(target)
        except Exception as exc:
            print(f"❌ {exc}")
            return 1
        print(f"✅ Активная модель: {result['model']['name']} ({result['model']['id']})")
        return 0
    print("Команды: vortex model [list|current|select <номер|id>] [--json]")
    return 2
