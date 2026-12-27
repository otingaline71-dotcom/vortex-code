"""Tests for AI-built 3D games: builder, manager, API, CLI, env and assets."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from vortexcode.three_d import (
    SCENE_SYSTEM_PROMPT,
    Game3DRecord,
    Scene,
    SceneObject,
    ThreeDError,
    ThreeDGameManager,
    ThreeDGameNotFound,
    create_game_manager,
    fallback_scene_from_prompt,
    generate_scene_with_ai,
    generate_scene_with_ai_detailed,
    resolve_games_root,
    scene_from_text,
    slugify,
)
from vortexcode.three_d.api import create_three_d_router
from vortexcode.three_d.cli import run_3d_cli
from vortexcode.three_d.manager import ASSETS_DIR, ENGINE_JS_NAME


def _custom_scene(marker: str = "ai_custom_orb", goal: str = "showcase") -> dict:
    return {
        "title": "AI Custom Scene",
        "sky_color": "#123456",
        "ground_color": "#654321",
        "ambient": 0.6,
        "player_start": [0, 0, 5],
        "camera_mode": "first" if goal in ("shooter", "reach") else "third",
        "goal": goal,
        "goal_text": "Тестовая цель",
        "objects": [
            {
                "id": marker,
                "kind": "sphere",
                "position": [0, 1, 0],
                "scale": [1, 1, 1],
                "color": "#ff00aa",
                "spin": 45,
                "solid": False,
            }
        ]
        + (
            [
                {
                    "id": "ai_enemy_1",
                    "kind": "box",
                    "position": [0, 0.9, -2],
                    "scale": [0.8, 1.8, 0.6],
                    "color": "#f38ba8",
                    "enemy": True,
                    "solid": False,
                }
            ]
            if goal == "shooter"
            else []
        ),
    }


# ---------------------------------------------------------------------------
# Models and AI scene builder
# ---------------------------------------------------------------------------
def test_models_validate_scene_fields_and_shooter_settings() -> None:
    obj = SceneObject(position=[1, 2, 3], scale=[-2, 0, 4], color="#ABCDEF", enemy=True)
    assert obj.position == [1.0, 2.0, 3.0]
    assert obj.scale == [2.0, 0.05, 4.0]
    assert obj.color == "#abcdef"
    assert obj.enemy is True

    with pytest.raises(ValidationError):
        SceneObject(color="red")
    with pytest.raises(ValidationError):
        SceneObject(position=[1, 2])
    with pytest.raises(ValidationError):
        Scene(camera_mode="orbit")
    with pytest.raises(ValidationError):
        Scene(ambient=1.5)
    with pytest.raises(ValidationError):
        Scene(kills_to_win=-1)

    record = Game3DRecord(
        slug="demo",
        name="Demo",
        scene=Scene(objects=[obj]),
    )
    summary = record.summary()
    assert summary["slug"] == "demo"
    assert summary["objects"] == 1
    assert summary["goal"] == "collect"
    assert "template" not in summary
    assert not hasattr(record, "template")


def test_ai_builder_uses_model_generated_scene_not_a_template() -> None:
    model_scene = _custom_scene("unique_object_from_ai")
    seen_messages: list[list[dict[str, str]]] = []

    def fake_chat(messages: list[dict[str, str]]) -> dict[str, str]:
        seen_messages.append(messages)
        return {"content": "```json\n" + json.dumps(model_scene, ensure_ascii=False) + "\n```"}

    scene, source = generate_scene_with_ai_detailed(
        "придумай космическую сцену с фиолетовым шаром",
        chat_fn=fake_chat,
    )
    assert source == "ai"
    assert scene.title == "AI Custom Scene"
    assert scene.sky_color == "#123456"
    assert [obj.id for obj in scene.objects] == ["unique_object_from_ai"]
    assert scene.objects[0].color == "#ff00aa"
    assert seen_messages
    system_prompt = seen_messages[0][0]["content"]
    assert "JSON" in system_prompt and "objects" in system_prompt
    assert "шаблон" not in system_prompt.lower()
    assert SCENE_SYSTEM_PROMPT in system_prompt

    generated = generate_scene_with_ai("сделай шутер", chat_fn=fake_chat)
    # Shooter response lacked enemy validation -> fallback, but still a scene.
    assert generated.goal in ("shooter", "showcase")


def test_ai_builder_accepts_shooter_json_and_parses_wrapped_scene() -> None:
    shooter = _custom_scene("shooter_enemy", goal="shooter")

    def fake_chat(_messages: list[dict[str, str]]) -> str:
        return "Вот сцена:\n" + json.dumps({"scene": shooter}, ensure_ascii=False) + "\nend_of_scene"

    scene = generate_scene_with_ai("сделай CS 1.6 арену", chat_fn=fake_chat)
    assert scene.goal == "shooter"
    assert any(obj.enemy and obj.id == "ai_enemy_1" for obj in scene.objects)
    assert scene.camera_mode == "first"

    parsed = scene_from_text("```json\n" + json.dumps({"title": "T", "objects": []}) + "\n```")
    assert parsed.title == "T"


def test_ai_builder_falls_back_when_model_unavailable() -> None:
    def broken_chat(_messages: list[dict[str, str]]) -> str:
        raise RuntimeError("model offline")

    scene, source = generate_scene_with_ai_detailed("сделай арену как CS 1.6", chat_fn=broken_chat)
    assert source == "fallback"
    assert scene.goal == "shooter"
    assert any(obj.enemy for obj in scene.objects)
    assert scene.objects

    collect_scene = fallback_scene_from_prompt("собери светящиеся звёзды и монеты")
    assert collect_scene.goal == "collect"
    assert any(obj.collectible for obj in collect_scene.objects)

    maze_scene = fallback_scene_from_prompt("сделай лабиринт")
    assert maze_scene.goal == "reach"
    assert any(obj.goal for obj in maze_scene.objects)

    scene_a = fallback_scene_from_prompt("космическая сцена про Марс")
    scene_b = fallback_scene_from_prompt("подводная сцена про китов")
    assert scene_a.title != scene_b.title
    assert [obj.id for obj in scene_a.objects] != [obj.id for obj in scene_b.objects] or [
        obj.color for obj in scene_a.objects
    ] != [obj.color for obj in scene_b.objects]


# ---------------------------------------------------------------------------
# Storage manager
# ---------------------------------------------------------------------------
def test_slugify_and_games_root_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert slugify("Космический сбор! 2") == "kosmicheskiy-sbor-2"
    assert slugify("***") == "game"

    from vortexcode.three_d import manager as manager_mod

    env_override = tmp_path / "override-games"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(env_override))
    assert resolve_games_root(tmp_path / "workspace") == env_override.resolve()

    monkeypatch.delenv("VORTEX_3D_GAMES_DIR")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert resolve_games_root(workspace) == (workspace / "3d_games").resolve()

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    desktop = tmp_path / "desktop"
    desktop.mkdir()
    monkeypatch.setattr(manager_mod, "REPO_ROOT", repo_root)
    assert resolve_games_root(repo_root, desktop) == (desktop / "Vortex3DGames").resolve()


def test_manager_uses_custom_scene_and_exports_offline_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ThreeDGameManager(tmp_path / "games")
    scene = _custom_scene("ai_unique_orb")
    record = manager.create_game(
        "Космический сбор!",
        scene=scene,
        description="Сцена от ИИ",
        prompt="придумай космическую сцену",
    )
    assert record.slug == "kosmicheskiy-sbor"
    assert not hasattr(record, "template")
    game_dir = manager.root / record.slug
    for name in ("game.json", "index.html", ENGINE_JS_NAME):
        assert (game_dir / name).is_file()
    assert (game_dir / ENGINE_JS_NAME).read_bytes() == (ASSETS_DIR / ENGINE_JS_NAME).read_bytes()
    html = (game_dir / "index.html").read_text(encoding="utf-8")
    assert "window.GAME3D_SCENE =" in html
    assert "ai_unique_orb" in html and "#ff00aa" in html
    assert '<script src="engine3d.js"></script>' in html
    assert "https://" not in html and "http://" not in html and "cdn" not in html.lower()
    saved = json.loads((game_dir / "game.json").read_text(encoding="utf-8"))
    assert saved["scene"]["objects"][0]["id"] == "ai_unique_orb"
    assert "template" not in saved

    # Duplicate names get unique slugs.
    duplicate = manager.create_game("Космический сбор!", scene=scene)
    assert duplicate.slug == "kosmicheskiy-sbor-2"

    # Creating without an explicit scene still returns a unique generated scene.
    generated = manager.create_game("Сделай лабиринт", prompt="сделай лабиринт с выходом")
    assert generated.scene.objects
    assert generated.scene.goal == "reach"

    listed = manager.list_games()
    assert {game["slug"] for game in listed} == {
        "kosmicheskiy-sbor",
        "kosmicheskiy-sbor-2",
        "sdelay-labirint",
    }
    assert all("template" not in game for game in listed)

    scene_data = manager.get_record(record.slug).scene.model_dump()
    scene_data["objects"].append(
        {
            "id": "new_star",
            "kind": "sphere",
            "position": [0, 2, 0],
            "scale": [0.5, 0.5, 0.5],
            "color": "#ff00aa",
            "collectible": True,
            "solid": False,
        }
    )
    updated = manager.update_game(
        record.slug,
        name="Космический сбор v2",
        description="Обновлено",
        scene_data=scene_data,
    )
    assert updated.name == "Космический сбор v2"
    assert updated.description == "Обновлено"
    assert any(obj.id == "new_star" for obj in updated.scene.objects)
    assert "new_star" in (game_dir / "index.html").read_text(encoding="utf-8")

    with pytest.raises(ThreeDError):
        manager.update_game(record.slug, scene_data={"objects": "not-a-list"})
    with pytest.raises(ThreeDError):
        manager.create_game("Bad", scene=_custom_scene("bad"), scene_overrides={"sky_color": "nope"})
    with pytest.raises(ThreeDGameNotFound):
        manager.get_record("../escape")
    with pytest.raises(ThreeDGameNotFound):
        manager.get_record("UPPERCASE")
    with pytest.raises(ThreeDGameNotFound):
        manager.get_record("missing")

    (game_dir / "index.html").unlink()
    regenerated = manager.game_html_path(record.slug)
    assert regenerated.is_file()
    assert "window.GAME3D_SCENE =" in regenerated.read_text(encoding="utf-8")

    assert manager.delete_game(record.slug) is True
    assert manager.delete_game(record.slug) is False
    with pytest.raises(ThreeDGameNotFound):
        manager.get_record(record.slug)


def test_manager_escapes_html_and_engine_supports_shooter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = ThreeDGameManager(tmp_path / "games")
    record = manager.create_game("<b>Game</b></script>", scene=_custom_scene())
    html = (manager.root / record.slug / "index.html").read_text(encoding="utf-8")
    assert "&lt;b&gt;Game&lt;/b&gt;&lt;/script&gt;" in html
    assert "</script><b>" not in html
    assert "Game</b></script>" not in html

    engine = (ASSETS_DIR / ENGINE_JS_NAME).read_text(encoding="utf-8")
    assert 'getContext("webgl")' in engine
    assert "updateShooter" in engine and "function shoot" in engine and "raycastWalls" in engine
    assert "https://" not in engine and "http://" not in engine
    editor = (ASSETS_DIR / "editor.html").read_text(encoding="utf-8")
    assert "/api/3d/games" in editor and "/3d/games/" in editor
    assert "/api/3d/templates" not in editor
    assert "https://" not in editor and "http://" not in editor

    cs = manager.create_game("CS Test", scene=_custom_scene("cs_ai_e", goal="shooter"))
    cs_html = (manager.root / cs.slug / "index.html").read_text(encoding="utf-8")
    assert 'id="weapon-view"' in cs_html and 'id="hud-health"' in cs_html

    node = shutil.which("node")
    if node:
        subprocess.run([node, "--check", str(ASSETS_DIR / ENGINE_JS_NAME)], check=True)


def test_manager_run_game_file_and_server_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ThreeDGameManager(tmp_path / "games")
    record = manager.create_game("Запуск", scene=_custom_scene())
    opened: list[tuple[str, str]] = []

    import vortexcode.desktop as desktop

    monkeypatch.setattr(
        desktop,
        "open_with_default",
        lambda path: opened.append(("file", str(path))) or True,
    )
    monkeypatch.setattr(
        desktop,
        "open_in_browser",
        lambda url: opened.append(("url", url)) or True,
    )

    result = manager.run_game(record.slug, port=None, open_browser=True)
    assert result["slug"] == record.slug
    assert result["url"].startswith("file://")
    assert result["opened"] is True
    assert opened[-1][0] == "file"

    monkeypatch.setattr(manager, "_server_ready", lambda port: True)
    result_http = manager.run_game(record.slug, port=8765, open_browser=True)
    assert result_http["url"] == f"http://127.0.0.1:8765/3d/games/{record.slug}/play"
    assert opened[-1] == ("url", result_http["url"])
    assert manager.run_game(record.slug, port=None, open_browser=False)["opened"] is False


def test_create_game_manager_uses_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VORTEX_3D_GAMES_DIR", raising=False)
    manager = create_game_manager(workspace_dir=tmp_path / "ws")
    assert manager.root == (tmp_path / "ws" / "3d_games").resolve()
    assert isinstance(manager, ThreeDGameManager)


# ---------------------------------------------------------------------------
# FastAPI routes + web editor/player
# ---------------------------------------------------------------------------
def test_three_d_api_ai_create_crud_preview_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vortexcode.three_d.api as api_mod

    manager = ThreeDGameManager(tmp_path / "games")
    app = FastAPI()
    app.include_router(create_three_d_router(manager))
    generated_scene = Scene.model_validate(_custom_scene("api_ai_generated"))

    def fake_generate(prompt: str, **_kwargs):
        assert "космический" in prompt.lower() or prompt
        return generated_scene

    monkeypatch.setattr(api_mod, "generate_scene_with_ai", fake_generate)

    with TestClient(app) as client:
        assert client.get("/api/3d/templates").status_code == 404
        editor = client.get("/3d")
        assert editor.status_code == 200
        assert "VortexCode 3D Studio" in editor.text
        assert "/api/3d/games" in editor.text

        created = client.post(
            "/api/3d/games",
            json={
                "name": "API Game",
                "description": "космический уровень",
                "prompt": "космический уровень",
            },
        )
        assert created.status_code == 200
        payload = created.json()
        slug = payload["slug"]
        assert slug == "api-game"
        assert payload["play_url"] == f"/3d/games/{slug}/play"
        assert payload["scene"]["objects"][0]["id"] == "api_ai_generated"
        assert "template" not in payload

        explicit = client.post(
            "/api/3d/games",
            json={"name": "Explicit", "scene": _custom_scene("explicit_scene_obj")},
        )
        assert explicit.status_code == 200
        assert explicit.json()["scene"]["objects"][0]["id"] == "explicit_scene_obj"

        bad = client.post("/api/3d/games", json={"name": "Bad", "scene_overrides": {"sky_color": "x"}})
        assert bad.status_code == 400

        assert client.get("/api/3d/games").status_code == 200
        assert client.get(f"/api/3d/games/{slug}").status_code == 200
        assert client.get("/api/3d/games/missing").status_code == 404
        assert client.get("/api/3d/games/..%2Fescape").status_code == 404

        manifest = client.get(f"/3d/games/{slug}/game.json")
        assert manifest.status_code == 200
        assert manifest.json()["slug"] == slug
        play = client.get(f"/3d/games/{slug}/play")
        assert play.status_code == 200
        assert "window.GAME3D_SCENE =" in play.text
        engine = client.get(f"/3d/games/{slug}/engine3d.js")
        assert engine.status_code == 200
        assert "requestAnimationFrame" in engine.text

        updated_scene = payload["scene"]
        updated_scene["title"] = "Updated title"
        updated = client.put(
            f"/api/3d/games/{slug}",
            json={"name": "Updated API Game", "scene": updated_scene},
        )
        assert updated.status_code == 200
        assert updated.json()["name"] == "Updated API Game"
        assert updated.json()["scene"]["title"] == "Updated title"
        assert client.put(f"/api/3d/games/{slug}", json={"scene": {"ambient": 99}}).status_code == 400
        assert client.put("/api/3d/games/missing", json={"name": "x"}).status_code == 404

        deleted = client.delete(f"/api/3d/games/{slug}")
        assert deleted.status_code == 200 and deleted.json()["ok"] is True
        assert client.delete(f"/api/3d/games/{slug}").status_code == 404


def test_client_port_server_mounts_three_d_router(tmp_path: Path) -> None:
    from vortexcode.bridge.client_port_server import create_app

    app = create_app(workspace_dir=tmp_path, port=8765)
    try:
        with TestClient(app) as client:
            assert client.get("/api/3d/games").status_code == 200
            assert client.get("/api/3d/templates").status_code == 404
            editor = client.get("/3d")
            assert editor.status_code == 200
            assert "VortexCode 3D Studio" in editor.text
            created = client.post(
                "/api/3d/games",
                json={"name": "Server Game", "scene": _custom_scene("server_scene_obj")},
            )
            assert created.status_code == 200
            slug = created.json()["slug"]
            assert client.get(f"/3d/games/{slug}/play").status_code == 200
    finally:
        env = app.state.vortex.env
        try:
            env.memory.store.close()
        except Exception:
            pass
        env.close()


# ---------------------------------------------------------------------------
# CLI and agent commands
# ---------------------------------------------------------------------------
def test_3d_cli_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import vortexcode.three_d.cli as cli_mod
    from vortexcode.launcher.cli import _BUILTIN_COMMANDS
    from vortexcode.launcher.parser import build_parser

    assert "3d" in _BUILTIN_COMMANDS
    assert build_parser().parse_args(["3d"]).command == "3d"

    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(tmp_path / "games"))
    from vortexcode.three_d.manager import ThreeDGameManager

    import vortexcode.desktop as desktop

    monkeypatch.setattr(desktop, "open_with_default", lambda path: True)
    monkeypatch.setattr(desktop, "open_in_browser", lambda url: True)
    monkeypatch.setattr(ThreeDGameManager, "_server_ready", lambda self, port: False)

    ai_scene = Scene.model_validate(_custom_scene("cli_ai_object"))
    monkeypatch.setattr(
        cli_mod,
        "generate_scene_with_ai_detailed",
        lambda prompt, **_kwargs: (ai_scene, "ai"),
    )

    assert run_3d_cli([], workspace_dir=tmp_path) == 0
    help_out = capsys.readouterr().out
    assert "Использование" in help_out and "templates" not in help_out

    assert run_3d_cli(["create"], workspace_dir=tmp_path) == 2
    assert "Использование" in capsys.readouterr().out

    assert run_3d_cli(["create", "Моя игра", "описание уровня"], workspace_dir=tmp_path) == 0
    out = capsys.readouterr().out
    slug = "moya-igra"
    assert slug in out and "генератор: ИИ" in out
    saved = json.loads(
        (tmp_path / "games" / slug / "game.json").read_text(encoding="utf-8")
    )
    assert saved["scene"]["objects"][0]["id"] == "cli_ai_object"
    assert "template" not in saved

    assert run_3d_cli(["list"], workspace_dir=tmp_path) == 0
    list_out = capsys.readouterr().out
    assert slug in list_out and "шаблон" not in list_out.lower()

    assert run_3d_cli(["dir"], workspace_dir=tmp_path) == 0
    assert str((tmp_path / "games").resolve()) in capsys.readouterr().out

    scene_file = tmp_path / "scene.json"
    scene_file.write_text(json.dumps(_custom_scene("from_file_obj")), encoding="utf-8")
    assert run_3d_cli(["create", "From File", "--scene", str(scene_file)], workspace_dir=tmp_path) == 0
    assert "from-file" in capsys.readouterr().out
    saved_file = json.loads(
        (tmp_path / "games" / "from-file" / "game.json").read_text(encoding="utf-8")
    )
    assert saved_file["scene"]["objects"][0]["id"] == "from_file_obj"

    assert run_3d_cli(["run"], workspace_dir=tmp_path) == 2
    assert "Использование" in capsys.readouterr().out
    assert run_3d_cli(["run", slug], workspace_dir=tmp_path) == 0
    run_out = capsys.readouterr().out
    assert slug in run_out and "file://" in run_out
    assert run_3d_cli(["delete", slug], workspace_dir=tmp_path) == 0
    assert "удалена" in capsys.readouterr().out
    assert run_3d_cli(["delete", slug], workspace_dir=tmp_path) == 1
    assert "не найдена" in capsys.readouterr().err
    assert run_3d_cli(["templates"], workspace_dir=tmp_path) == 2
    assert "Неизвестная команда" in capsys.readouterr().err


def test_vortex_env_3d_commands_build_custom_scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
    import vortexcode.desktop as desktop

    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(tmp_path / "games"))
    monkeypatch.delenv("VORTEX_CLIENT_PORT", raising=False)
    opened: list[tuple[str, str]] = []
    monkeypatch.setattr(
        desktop,
        "open_with_default",
        lambda path: opened.append(("file", str(path))) or True,
    )
    monkeypatch.setattr(
        desktop,
        "open_in_browser",
        lambda url: opened.append(("url", url)) or True,
    )
    env = VortexEnv(EnvironmentConfig(workspace_dir=tmp_path / "ws"))
    try:
        assert "3D-игр пока нет" in env.communicate("list_3d_games")
        assert "Usage" in env.communicate("make_3d_game")

        # Plain request -> unique fallback generated scene, no preset templates.
        created = env.communicate('make_3d_game "Космический сбор" "собери звёзды и монеты"')
        assert "✅" in created and "kosmicheskiy-sbor" in created
        saved = json.loads(
            (tmp_path / "games" / "kosmicheskiy-sbor" / "game.json").read_text(encoding="utf-8")
        )
        assert saved["scene"]["goal"] == "collect"
        assert any(obj["collectible"] for obj in saved["scene"]["objects"])
        assert "template" not in saved

        # Multiline custom JSON generated by an AI agent is saved verbatim.
        custom = _custom_scene("env_custom_ai_obj")
        action = (
            'make_3d_game "AI Custom" "уровень от ИИ"\n'
            + json.dumps(custom, ensure_ascii=False)
            + "\nend_of_scene"
        )
        custom_out = env.communicate(action)
        assert "✅" in custom_out and "scene-json" in custom_out
        custom_saved = json.loads(
            (tmp_path / "games" / "ai-custom" / "game.json").read_text(encoding="utf-8")
        )
        assert [obj["id"] for obj in custom_saved["scene"]["objects"]] == ["env_custom_ai_obj"]

        scene_file = tmp_path / "custom.json"
        scene_file.write_text(json.dumps(_custom_scene("env_file_obj")), encoding="utf-8")
        file_out = env.communicate(f'make_3d_game "From Agent File" --scene-file "{scene_file}"')
        assert "✅" in file_out and "scene-file" in file_out
        file_saved = json.loads(
            (tmp_path / "games" / "from-agent-file" / "game.json").read_text(encoding="utf-8")
        )
        assert file_saved["scene"]["objects"][0]["id"] == "env_file_obj"

        html_file = tmp_path / "race.html"
        html_file.write_text(
            "<!DOCTYPE html><html><head><title>Гонки</title></head>"
            "<body><canvas></canvas><script>window.race=true;</script></body></html>",
            encoding="utf-8",
        )
        html_out = env.communicate(f'make_3d_game "Racing HTML" --html-file "{html_file}"')
        assert "✅" in html_out and "формат: html" in html_out
        html_saved = json.loads(
            (tmp_path / "games" / "racing-html" / "game.json").read_text(encoding="utf-8")
        )
        assert html_saved["format"] == "html"
        assert "window.race=true" in (
            tmp_path / "games" / "racing-html" / "index.html"
        ).read_text(encoding="utf-8")

        cs_out = env.communicate('make_3d_game "CS Arena" "арена как CS 1.6 с ботами"')
        assert "✅" in cs_out
        cs_saved = json.loads(
            (tmp_path / "games" / "cs-arena" / "game.json").read_text(encoding="utf-8")
        )
        assert cs_saved["scene"]["goal"] == "shooter"
        assert any(obj.get("enemy") for obj in cs_saved["scene"]["objects"])

        listed = env.communicate("list_3d_games")
        assert "ai-custom" in listed and "cs-arena" in listed
        assert "шаблон" not in listed.lower()

        assert "Usage" in env.communicate("run_3d_game")
        run_result = env.communicate("run_3d_game kosmicheskiy-sbor")
        assert "Запуск 3D-игры" in run_result and "file://" in run_result
        assert opened[-1][0] == "file"

        editor = env.communicate("open_3d_editor 9001")
        assert "http://127.0.0.1:9001/3d" in editor
        assert opened[-1] == ("url", "http://127.0.0.1:9001/3d")

        deleted = env.communicate("delete_3d_game kosmicheskiy-sbor")
        assert "удалена" in deleted
        assert "не найдена" in env.communicate("delete_3d_game kosmicheskiy-sbor")
        assert "Usage" in env.communicate("delete_3d_game")
        assert "❌ 3D" in env.communicate("run_3d_game missing-slug")
    finally:
        env.close()


def test_vortex_env_3d_root_is_stable_across_desktop_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv

    games_root = tmp_path / "games"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(games_root))
    env = VortexEnv(EnvironmentConfig(workspace_dir=tmp_path / "ws"))
    try:
        env.desktop_dir = tmp_path / "some-project"
        out = env.communicate('make_3d_game "Stable Root" "простой уровень"')
        assert "✅" in out
        assert (games_root / "stable-root" / "index.html").is_file()
        assert not (tmp_path / "some-project" / "Vortex3DGames").exists()
    finally:
        env.close()


def test_vortex_env_release_gate_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
    from vortexcode.release import docker_gate

    calls: list[dict[str, object]] = []

    class DummyResult:
        def format_report(self) -> str:
            return "=== Dummy Gate PASSED ==="

    def fake_run_docker_gate(**kwargs: object) -> DummyResult:
        calls.append(kwargs)
        return DummyResult()

    monkeypatch.setattr(docker_gate, "run_docker_gate", fake_run_docker_gate)
    env = VortexEnv(EnvironmentConfig(workspace_dir=tmp_path / "ws"))
    try:
        out = env.communicate(
            f"docker_gate --workspace {tmp_path} --engine podman --keep-image --timeout 12"
        )
        assert "Dummy Gate PASSED" in out
        assert calls and calls[0]["engine"] == "podman"
        assert calls[0]["keep_image"] is True
        assert calls[0]["timeout"] == 12.0
        assert Path(str(calls[0]["workspace"])) == tmp_path
    finally:
        env.close()


def test_tool_catalog_prompts_and_guardrails_include_ai_3d_and_gate() -> None:
    from vortexcode.agent.mode_prompts import THREE_D_RULES, apply_mode_overrides
    from vortexcode.security.guardrails import _STRUCTURED_COMMANDS, assess_command
    from vortexcode.tools.tool_catalog import TOOL_SPECS, render_tools_prompt

    specs = {spec.name: spec for spec in TOOL_SPECS}
    for name in (
        "make_3d_game",
        "list_3d_games",
        "run_3d_game",
        "open_3d_editor",
        "delete_3d_game",
        "docker_gate",
    ):
        assert name in specs
        assert name in _STRUCTURED_COMMANDS
    prompt = render_tools_prompt()
    assert "make_3d_game" in prompt and "run_3d_game" in prompt and "docker_gate" in prompt
    assert "3D-ИГРЫ" in THREE_D_RULES
    assert "collect|maze|parkour|showcase" not in THREE_D_RULES

    class Templates:
        system_template = "base"

    config = SimpleNamespace(templates=Templates())
    apply_mode_overrides(config, "hybrid")
    assert "3D-ИГРЫ И ВИЗУАЛИЗАЦИЯ" in config.templates.system_template
    apply_mode_overrides(config, "hybrid")
    assert config.templates.system_template.count("3D-ИГРЫ И ВИЗУАЛИЗАЦИЯ") == 1

    decision = assess_command('make_3d_game "Demo" "описание"', Path.cwd())
    assert decision.allowed and not decision.requires_confirmation
    decision_gate = assess_command("docker_gate --workspace .", Path.cwd())
    assert decision_gate.allowed


def test_ai_builder_creates_full_html_game_for_racing_request() -> None:
    from vortexcode.three_d import (
        generate_html_game_with_ai_detailed,
        should_build_html,
    )

    racing_prompt = (
        "Сделай игру ГОНКИ: машина управляется стрелками или WASD, камера следует за машиной, "
        "максимальная скорость, закрытая трасса с границами, 3-5 соперников с ИИ, 3 круга, таймер, "
        "таблица результатов, старт/пауза/рестарт. Сначала покажи план, затем полный рабочий код."
    )
    assert should_build_html(racing_prompt) is True
    assert should_build_html("напиши мне игру на подобие cs 1.6") is False

    html_answer = """План:
1. canvas
2. физика
```html
<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><title>Турбо Гонки</title></head>
<body><canvas id="c"></canvas><script>const c=document.getElementById('c');</script></body></html>
```"""
    seen: list[list[dict[str, str]]] = []

    def fake_chat(messages: list[dict[str, str]]) -> str:
        seen.append(messages)
        return html_answer

    html, source = generate_html_game_with_ai_detailed(racing_prompt, chat_fn=fake_chat)
    assert source == "ai"
    assert html.startswith("<!DOCTYPE html>")
    assert "Турбо Гонки" in html and "<canvas" in html
    assert "```" not in html
    assert seen and "HTML" in seen[0][0]["content"]

    # Fallback must never mistake "максимальная скорость" for "кс"/CS.
    scene = fallback_scene_from_prompt(racing_prompt)
    assert scene.goal != "shooter"
    assert scene.title != "Counter-Strike Arena"

    # External CDN dependencies are rejected to keep games offline.
    def bad_chat(_messages: list[dict[str, str]]) -> str:
        return '<!DOCTYPE html><html><head><script src="https://cdn.example/x.js"></script></head><body><canvas></canvas><script></script></body></html>'

    with pytest.raises(ValueError):
        generate_html_game_with_ai_detailed(racing_prompt, chat_fn=bad_chat)


def test_manager_and_api_custom_html_games(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ThreeDGameManager(tmp_path / "games")
    html = (
        "<!DOCTYPE html><html lang='ru'><head><title>Турбо Гонки</title></head>"
        "<body><canvas id='race'></canvas><script>window.__race = true;</script></body></html>"
    )
    record = manager.create_game(
        "Турбо Гонки",
        html=html,
        description="Полная HTML-игра от ИИ",
        prompt="сделай гонки",
    )
    assert record.format == "html"
    assert record.summary()["goal"] == "custom"
    game_dir = manager.root / record.slug
    assert (game_dir / "index.html").read_text(encoding="utf-8") == html
    saved = json.loads((game_dir / "game.json").read_text(encoding="utf-8"))
    assert saved["format"] == "html"
    assert "template" not in saved

    updated = manager.update_game(record.slug, name="Турбо Гонки 2", description="обновлено")
    assert updated.format == "html"
    assert (game_dir / "index.html").read_text(encoding="utf-8") == html
    assert manager.game_html_path(record.slug).read_text(encoding="utf-8") == html

    opened: list[tuple[str, str]] = []
    import vortexcode.desktop as desktop

    monkeypatch.setattr(desktop, "open_with_default", lambda path: opened.append(("file", str(path))) or True)
    result = manager.run_game(record.slug, port=None, open_browser=True)
    assert result["opened"] is True and opened[-1][0] == "file"

    app = FastAPI()
    app.include_router(create_three_d_router(manager))
    with TestClient(app) as client:
        play = client.get(f"/3d/games/{record.slug}/play")
        assert play.status_code == 200
        assert play.text == html
        manifest = client.get(f"/3d/games/{record.slug}/game.json")
        assert manifest.status_code == 200
        assert manifest.json()["format"] == "html"
