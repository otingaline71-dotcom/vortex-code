"""Storage and export manager for simple WebGL 3D games."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import urllib.request
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from vortexcode import REPO_ROOT

from .models import Game3DRecord, Scene, utc_now
from .builder import fallback_scene_from_prompt, scene_from_data

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ENGINE_JS_NAME = "engine3d.js"


class ThreeDError(RuntimeError):
    """Base error for 3D game manager operations."""


class ThreeDGameNotFound(ThreeDError):
    """Requested 3D game does not exist."""


_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
    "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def slugify(name: str) -> str:
    text = str(name or "").strip().lower()
    text = "".join(_TRANSLIT.get(char, char) for char in text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:48] or "game"


def default_desktop_dir() -> Path:
    for name in ("Рабочий стол", "Desktop"):
        candidate = Path.home() / name
        if candidate.is_dir():
            return candidate.resolve()
    try:
        user_dirs = Path.home() / ".config" / "user-dirs.dirs"
        if user_dirs.is_file():
            for line in user_dirs.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("XDG_DESKTOP_DIR="):
                    raw = line.split("=", 1)[1].strip().strip('"').replace("$HOME", str(Path.home()))
                    candidate = Path(raw).expanduser().resolve()
                    if candidate.is_dir():
                        return candidate
    except OSError:
        pass
    return (Path.home() / "Desktop").resolve()


def resolve_games_root(
    workspace_dir: str | Path | None = None,
    desktop_dir: str | Path | None = None,
) -> Path:
    override = (os.environ.get("VORTEX_3D_GAMES_DIR") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if workspace_dir is not None:
        ws = Path(workspace_dir).expanduser().resolve()
        if ws == REPO_ROOT.resolve():
            base = Path(desktop_dir).expanduser().resolve() if desktop_dir else default_desktop_dir()
            return base / "Vortex3DGames"
        return ws / "3d_games"
    return default_desktop_dir() / "Vortex3DGames"


_INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>%%TITLE%% — VortexCode 3D</title>
<style>
  html, body { margin: 0; width: 100%; height: 100%; overflow: hidden; background: #11111b;
    color: #cdd6f4; font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
  #game-canvas { width: 100%; height: 100%; display: block; }
  #hud { position: fixed; left: 16px; top: 14px; pointer-events: none; user-select: none;
    background: rgba(17, 17, 27, 0.72); border: 1px solid #45475a; border-radius: 12px;
    padding: 10px 14px; min-width: 220px; max-width: min(520px, 80vw);
    box-shadow: 0 8px 24px rgba(0,0,0,.35); backdrop-filter: blur(6px); }
  #hud-title { font-size: 16px; font-weight: 700; color: #b4befe; margin-bottom: 4px; }
  #hud-goal { font-size: 13px; color: #a6adc8; margin-bottom: 8px; }
  .hud-row { display: flex; gap: 14px; font-size: 13px; color: #cdd6f4; margin-top: 3px; }
  .hud-row.shooter-only { display: none; }
  body.shooter .hud-row.shooter-only { display: flex; }
  .hud-label { color: #6c7086; }
  #damage-vignette { position: fixed; inset: 0; pointer-events: none; opacity: 0; z-index: 2;
    background: radial-gradient(circle at center, rgba(243,139,168,0) 35%, rgba(243,139,168,.6) 100%); }
  body:not(.shooter) #damage-vignette { display: none; }
  #weapon-view { display: none; position: fixed; right: 28px; bottom: 42px; width: 230px;
    height: 150px; pointer-events: none; z-index: 3; }
  body.shooter #weapon-view { display: block; }
  .weapon-main { position: absolute; inset: 0; }
  #weapon-view.firing .weapon-main { animation: weapon-recoil .12s ease-out; }
  #weapon-view.reloading { opacity: .55; }
  .weapon-body { position: absolute; right: 20px; bottom: 20px; width: 150px; height: 26px;
    background: linear-gradient(180deg, #2b2b38, #11111b); border: 1px solid #45475a;
    border-radius: 4px 10px 6px 4px; transform: rotate(-18deg);
    box-shadow: 0 8px 18px rgba(0,0,0,.45); }
  .weapon-barrel { position: absolute; right: -58px; bottom: 48px; width: 90px; height: 10px;
    background: #1a1a24; border: 1px solid #45475a; border-radius: 3px; transform: rotate(-18deg); }
  .weapon-mag { position: absolute; right: 85px; bottom: 6px; width: 28px; height: 62px;
    background: linear-gradient(180deg, #313244, #1a1a24); border: 1px solid #45475a;
    border-radius: 4px; transform: rotate(-8deg); }
  .weapon-stock { position: absolute; right: 152px; bottom: 8px; width: 74px; height: 30px;
    background: linear-gradient(180deg, #3b2a1e, #241812); border: 1px solid #45475a;
    border-radius: 6px 4px 4px 6px; transform: rotate(-8deg); }
  .weapon-label { position: absolute; right: 20px; bottom: -6px; color: #a6adc8;
    font-size: 12px; font-family: ui-monospace, monospace; text-shadow: 0 1px 2px #000; }
  @keyframes weapon-recoil {
    0% { transform: translate(0, 0) rotate(-18deg); }
    30% { transform: translate(-10px, 5px) rotate(-13deg); }
    100% { transform: translate(0, 0) rotate(-18deg); }
  }
  #hud-controls { position: fixed; bottom: 12px; left: 50%; transform: translateX(-50%);
    background: rgba(17, 17, 27, 0.72); border: 1px solid #313244; border-radius: 10px;
    padding: 6px 12px; color: #9399b2; font-size: 12px; pointer-events: none; user-select: none; }
  #overlay { position: fixed; inset: 0; display: flex; align-items: center; justify-content: center;
    background: rgba(17, 17, 27, 0.78); backdrop-filter: blur(4px); z-index: 10; }
  #overlay.hidden { display: none; }
  .overlay-card { background: #181825; border: 1px solid #45475a; border-radius: 16px;
    padding: 28px 34px; text-align: center; min-width: 280px; box-shadow: 0 20px 60px rgba(0,0,0,.5); }
  .overlay-card h1 { margin: 0 0 8px; color: #b4befe; font-size: 24px; }
  .overlay-card p { margin: 6px 0; color: #a6adc8; }
  #overlay button, #hud button { margin-top: 14px; cursor: pointer; border: 0; border-radius: 10px;
    background: #89b4fa; color: #11111b; font-weight: 700; padding: 10px 18px; font-size: 14px; }
  #overlay button:hover { background: #b4befe; }
  #hud .hud-btn { pointer-events: auto; margin-top: 10px; padding: 6px 12px; font-size: 12px; }
  #mode-badge { display: inline-block; padding: 2px 8px; border-radius: 999px;
    background: #313244; color: #89dceb; font-size: 11px; margin-bottom: 6px; }
  #crosshair { display: none; position: fixed; left: 50%; top: 50%; width: 6px; height: 6px;
    margin: -3px 0 0 -3px; border-radius: 50%; background: rgba(205, 214, 244, 0.9);
    box-shadow: 0 0 0 1px rgba(17, 17, 27, 0.75); pointer-events: none; z-index: 4; }
  body.first-person #crosshair { display: block; }
  body.shooter #crosshair { width: 14px; height: 14px; margin: -7px 0 0 -7px; background: transparent;
    border: 1px solid rgba(205, 214, 244, 0.85); box-shadow: none; border-radius: 50%; }
  body.shooter #crosshair::before { content: ""; position: absolute; left: 50%; top: -8px;
    width: 1px; height: 22px; margin-left: -0.5px; background: rgba(205, 214, 244, 0.85); }
  body.shooter #crosshair::after { content: ""; position: absolute; top: 50%; left: -8px;
    height: 1px; width: 22px; margin-top: -0.5px; background: rgba(205, 214, 244, 0.85); }
  body.shooter #crosshair.hit { background: #f38ba8; border-color: #f38ba8;
    box-shadow: 0 0 12px #f38ba8; }
</style>
</head>
<body>
<canvas id="game-canvas"></canvas>
<div id="crosshair"></div>
<div id="damage-vignette"></div>
<div id="weapon-view">
  <div class="weapon-main">
    <div class="weapon-barrel"></div>
    <div class="weapon-body"></div>
    <div class="weapon-mag"></div>
    <div class="weapon-stock"></div>
  </div>
  <div class="weapon-label"><span id="weapon-name">AK-47</span> · <span id="weapon-ammo">30 / ∞</span></div>
</div>
<div id="hud">
  <div id="mode-badge">3D · WebGL</div>
  <div id="hud-title">%%TITLE%%</div>
  <div id="hud-goal">%%GOAL%%</div>
  <div class="hud-row"><span><span class="hud-label">Счёт:</span> <b id="hud-score">0</b></span>
    <span><span class="hud-label">Время:</span> <b id="hud-time">0.0s</b></span></div>
  <div class="hud-row shooter-only">
    <span><span class="hud-label">Здоровье:</span> <b id="hud-health">100</b></span>
    <span><span class="hud-label">Патроны:</span> <b id="hud-ammo">30</b></span>
    <span><span class="hud-label">Врагов:</span> <b id="hud-enemies">0</b></span>
  </div>
  <button id="restart-hud-btn" class="hud-btn">↻ Заново (R)</button>
</div>
<div id="hud-controls">WASD / стрелки — движение · мышь (зажми) — обзор · Space — прыжок · R — заново</div>
<div id="overlay" class="hidden">
  <div class="overlay-card">
    <h1 id="overlay-title">Победа!</h1>
    <p id="overlay-text"></p>
    <button id="restart-btn">Играть снова</button>
  </div>
</div>
<script>
window.GAME3D_META = %%META_JSON%%;
window.GAME3D_SCENE = %%SCENE_JSON%%;
</script>
<script src="%%ENGINE_JS%%"></script>
</body>
</html>
"""


class ThreeDGameManager:
    """Create, edit, export and launch simple self-contained 3D WebGL games."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths
    def _game_dir(self, slug: str) -> Path:
        clean = str(slug or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", clean):
            raise ThreeDGameNotFound(f"Некорректный идентификатор 3D-игры: {slug!r}")
        path = (self.root / clean).resolve()
        try:
            path.relative_to(self.root)
        except ValueError as exc:
            raise ThreeDGameNotFound("Недопустимый путь 3D-игры") from exc
        return path

    def _unique_slug(self, name: str) -> str:
        base = slugify(name)
        candidate = base
        index = 2
        while (self.root / candidate).exists():
            candidate = f"{base}-{index}"
            index += 1
        return candidate

    # ------------------------------------------------------------------ list
    def list_records(self) -> list[Game3DRecord]:
        records: list[Game3DRecord] = []
        for directory in self.root.iterdir():
            if not directory.is_dir():
                continue
            manifest = directory / "game.json"
            if not manifest.is_file():
                continue
            try:
                records.append(Game3DRecord.model_validate_json(manifest.read_text(encoding="utf-8")))
            except (OSError, ValueError, ValidationError):
                continue
        records.sort(key=lambda item: item.updated_at, reverse=True)
        return records

    def list_games(self) -> list[dict[str, Any]]:
        return [record.summary() for record in self.list_records()]

    def get_record(self, slug: str) -> Game3DRecord:
        directory = self._game_dir(slug)
        manifest = directory / "game.json"
        if not manifest.is_file():
            raise ThreeDGameNotFound(f"3D-игра не найдена: {slug}")
        try:
            return Game3DRecord.model_validate_json(manifest.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as exc:
            raise ThreeDError(f"Не удалось прочитать игру {slug}: {exc}") from exc

    # ------------------------------------------------------------------ CRUD
    def create_game(
        self,
        name: str,
        *,
        description: str = "",
        prompt: str = "",
        scene: Scene | dict[str, Any] | None = None,
        html: str | None = None,
        scene_overrides: dict[str, Any] | None = None,
    ) -> Game3DRecord:
        clean_name = str(name or "").strip() or "3D-игра"
        game_format = "html" if html is not None else "scene"
        if html is not None:
            html_text = str(html or "").strip()
            if not html_text:
                raise ThreeDError("Пустой HTML-код игры")
            scene_obj = (
                scene_from_data(scene)
                if scene is not None
                else Scene(title=clean_name, goal="showcase", goal_text="Полная HTML-игра от ИИ")
            )
        elif scene is None:
            scene_obj = fallback_scene_from_prompt(" ".join([clean_name, description, prompt]))
        else:
            try:
                scene_obj = scene_from_data(scene)
            except ValidationError as exc:
                raise ThreeDError(f"Некорректная сцена 3D-игры: {exc}") from exc
            except ValueError as exc:
                raise ThreeDError(str(exc)) from exc
        if not scene_obj.title:
            scene_obj.title = clean_name
        if scene_overrides:
            if not isinstance(scene_overrides, dict):
                raise ThreeDError("scene_overrides должен быть JSON-объектом")
            try:
                merged = scene_obj.model_dump()
                merged.update(scene_overrides)
                scene_obj = Scene.model_validate(merged)
            except ValidationError as exc:
                raise ThreeDError(f"Некорректная сцена 3D-игры: {exc}") from exc
        slug = self._unique_slug(clean_name)
        now = utc_now()
        record = Game3DRecord(
            slug=slug,
            name=clean_name,
            description=str(description or "").strip()[:500],
            format=game_format,
            created_at=now,
            updated_at=now,
            scene=scene_obj,
        )
        return self._save_record(record, create=True, html_content=html)

    def save_record(self, record: Game3DRecord) -> Game3DRecord:
        return self._save_record(record, create=False)

    def _save_record(
        self,
        record: Game3DRecord,
        *,
        create: bool = False,
        html_content: str | None = None,
    ) -> Game3DRecord:
        directory = self._game_dir(record.slug)
        if create and directory.exists():
            raise ThreeDError(f"3D-игра уже существует: {record.slug}")
        directory.mkdir(parents=True, exist_ok=True)
        record.updated_at = utc_now()
        manifest = directory / "game.json"
        manifest.write_text(
            json.dumps(record.model_dump(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if record.format == "html":
            if html_content is not None:
                (directory / "index.html").write_text(html_content, encoding="utf-8")
            elif not (directory / "index.html").is_file():
                raise ThreeDError("Не найден index.html HTML-игры")
            return record
        source_engine = ASSETS_DIR / ENGINE_JS_NAME
        if not source_engine.is_file():
            raise ThreeDError(f"Не найден WebGL-движок: {source_engine}")
        shutil.copy2(source_engine, directory / ENGINE_JS_NAME)
        (directory / "index.html").write_text(self._render_html(record), encoding="utf-8")
        return record

    def _render_html(self, record: Game3DRecord) -> str:
        title = html.escape(record.name or record.scene.title or "3D-игра")
        goal = html.escape(record.scene.goal_text or f"Цель: {record.scene.goal}")
        scene_json = json.dumps(record.scene.model_dump(), ensure_ascii=False).replace("</", "<\\/")
        meta_json = json.dumps(
            {"slug": record.slug, "name": record.name},
            ensure_ascii=False,
        ).replace("</", "<\\/")
        return (
            _INDEX_TEMPLATE.replace("%%TITLE%%", title)
            .replace("%%GOAL%%", goal)
            .replace("%%SCENE_JSON%%", scene_json)
            .replace("%%META_JSON%%", meta_json)
            .replace("%%ENGINE_JS%%", ENGINE_JS_NAME)
        )

    def update_game(
        self,
        slug: str,
        *,
        name: str | None = None,
        description: str | None = None,
        scene_data: dict[str, Any] | None = None,
    ) -> Game3DRecord:
        record = self.get_record(slug)
        if name is not None and str(name).strip():
            record.name = str(name).strip()
        if description is not None:
            record.description = str(description).strip()[:500]
        if scene_data is not None:
            if not isinstance(scene_data, dict):
                raise ThreeDError("scene должен быть JSON-объектом")
            try:
                record.scene = Scene.model_validate(scene_data)
            except ValidationError as exc:
                raise ThreeDError(f"Некорректная сцена: {exc}") from exc
        return self._save_record(record, create=False)

    def delete_game(self, slug: str) -> bool:
        directory = self._game_dir(slug)
        if not directory.exists():
            return False
        if directory.is_dir() and not directory.is_symlink():
            shutil.rmtree(directory)
        else:
            directory.unlink(missing_ok=True)
        return True

    # ------------------------------------------------------------------ run / export
    def game_html_path(self, slug: str) -> Path:
        directory = self._game_dir(slug)
        html_path = directory / "index.html"
        if not html_path.is_file():
            record = self.get_record(slug)
            if record.format == "html":
                raise ThreeDError(f"У HTML-игры {slug} отсутствует index.html")
            self._save_record(record, create=False)
        return html_path

    def _server_ready(self, port: int) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.35) as resp:
                return int(getattr(resp, "status", 0)) == 200
        except Exception:
            return False

    def run_game(
        self,
        slug: str,
        *,
        port: int | None = None,
        open_browser: bool = True,
    ) -> dict[str, Any]:
        html_path = self.game_html_path(slug)
        url = html_path.as_uri()
        if port and self._server_ready(int(port)):
            url = f"http://127.0.0.1:{int(port)}/3d/games/{slug}/play"
        opened = False
        if open_browser:
            try:
                if url.startswith(("http://", "https://")):
                    from vortexcode.desktop import open_in_browser

                    opened = open_in_browser(url)
                else:
                    from vortexcode.desktop import open_with_default

                    opened = open_with_default(html_path)
            except Exception:
                opened = False
            if not opened:
                try:
                    import webbrowser

                    opened = bool(webbrowser.open(url, new=2))
                except Exception:
                    opened = False
        return {
            "slug": slug,
            "path": str(html_path),
            "url": url,
            "opened": bool(opened),
        }


def create_game_manager(
    workspace_dir: str | Path | None = None,
    desktop_dir: str | Path | None = None,
) -> ThreeDGameManager:
    return ThreeDGameManager(resolve_games_root(workspace_dir, desktop_dir))
