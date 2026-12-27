"""CLI commands for managing AI-built 3D games."""

from __future__ import annotations

import json
import sys
import webbrowser
from pathlib import Path

from .builder import generate_scene_with_ai_detailed, scene_from_data
from .manager import ThreeDError, create_game_manager


def _help() -> str:
    return (
        "Использование: vortex 3d <команда>\n"
        "  list                                       список созданных 3D-игр\n"
        "  create \"<название>\" [описание]            ИИ соберёт 3D-сцену с нуля\n"
        "  create \"<название>\" --scene scene.json    создать из готового JSON сцены\n"
        "  run <slug>                                 запустить 3D-игру в браузере\n"
        "  editor                                     открыть веб-редактор 3D Studio\n"
        "  delete <slug>                              удалить 3D-игру\n"
        "  dir                                        показать папку 3D-игр\n"
    )


def run_3d_cli(
    argv: list[str],
    *,
    workspace_dir: Path | None = None,
    port: int = 8765,
) -> int:
    args = list(argv or [])
    manager = create_game_manager(workspace_dir=workspace_dir)
    if not args or args[0] in ("-h", "--help", "help"):
        print(_help())
        return 0
    command = args[0].strip().lower()
    rest = args[1:]
    try:
        if command in ("list", "ls"):
            games = manager.list_games()
            if not games:
                print('3D-игр пока нет. Создай: vortex 3d create "Моя игра" "описание игры"')
                return 0
            for game in games:
                print(
                    f"{game['slug']:<28} {game['name']:<28} "
                    f"объектов={game['objects']:<3} цель={game['goal']:<8} {game['updated_at']}"
                )
            return 0
        if command == "dir":
            print(str(manager.root))
            return 0
        if command == "create":
            if not rest:
                print('Использование: vortex 3d create "<название>" [описание]')
                return 2
            name = rest[0]
            tail = rest[1:]
            scene = None
            source = "scene-file"
            if "--scene" in tail:
                index = tail.index("--scene")
                if index + 1 >= len(tail):
                    print("Использование: vortex 3d create \"<название>\" --scene <file.json>")
                    return 2
                scene_path = Path(tail[index + 1]).expanduser()
                try:
                    scene = scene_from_data(json.loads(scene_path.read_text(encoding="utf-8")))
                except Exception as exc:
                    print(f"Ошибка сцены: {exc}", file=sys.stderr)
                    return 2
                description = " ".join(tail[:index])
            else:
                description = " ".join(tail)
                scene, source = generate_scene_with_ai_detailed(
                    " ".join([name, description]).strip(),
                    title=name,
                )
            record = manager.create_game(
                name,
                description=description,
                prompt=description or name,
                scene=scene,
            )
            print(f"✅ 3D-игра создана: {record.name}")
            print(f"slug: {record.slug}")
            print(f"генератор: {'ИИ' if source == 'ai' else ('локальный fallback' if source == 'fallback' else source)}")
            print(f"цель: {record.scene.goal} · объектов: {len(record.scene.objects)}")
            print(f"путь: {manager.root / record.slug}")
            print(f"запуск: vortex 3d run {record.slug}")
            return 0
        if command == "run":
            if not rest:
                print("Использование: vortex 3d run <slug>")
                return 2
            result = manager.run_game(rest[0], port=port, open_browser=True)
            print(f"🎮 {result['slug']}: {result['url']}")
            print(f"файл: {result['path']}")
            if not result["opened"]:
                print("Браузер не открылся автоматически — открой ссылку вручную.")
            return 0
        if command == "editor":
            url = f"http://127.0.0.1:{port}/3d"
            webbrowser.open(url, new=2)
            print(f"3D Studio: {url}")
            return 0
        if command in ("delete", "remove"):
            if not rest:
                print("Использование: vortex 3d delete <slug>")
                return 2
            removed = manager.delete_game(rest[0])
            if removed:
                print(f"🗑 3D-игра удалена: {rest[0]}")
                return 0
            print(f"3D-игра не найдена: {rest[0]}", file=sys.stderr)
            return 1
    except (ThreeDError, ValueError) as exc:
        print(f"Ошибка 3D: {exc}", file=sys.stderr)
        return 2
    print(f"Неизвестная команда 3D: {command}\n{_help()}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(run_3d_cli(sys.argv[1:]))
