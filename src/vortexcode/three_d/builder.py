"""AI-driven and offline-safe 3D scene builder.

There are no preset game templates: the active language model designs a
complete scene JSON (objects, colours, mechanics and goal) for every request.
If no model is available, a small procedural fallback assembles a scene from
the same prompt so the game still launches instead of failing.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from typing import Any, Callable

from .models import Scene, SceneObject

ChatFn = Callable[[list[dict[str, str]]], Any]

SCENE_SYSTEM_PROMPT = """Ты — 3D-дизайнер игр для движка VortexCode WebGL.
По запросу пользователя придумай уникальную 3D-игру и верни ТОЛЬКО валидный JSON-объект сцены, без markdown и пояснений.

Схема сцены (все поля, кроме objects, имеют значения по умолчанию):
{
  "title": "Название игры",
  "sky_color": "#7aa2c8",
  "ground_color": "#b8a37a",
  "ambient": 0.65,
  "player_start": [0, 0, 11.5],
  "player_speed": 6.4,
  "jump_velocity": 8.8,
  "gravity": 22.0,
  "camera_mode": "first" или "third",
  "goal": "collect" | "reach" | "showcase" | "shooter",
  "goal_text": "Краткая цель и управление на русском",
  "kills_to_win": 10,
  "player_health": 100,
  "enemy_health": 60,
  "enemy_speed": 2.4,
  "enemy_damage": 8,
  "weapon_damage": 34,
  "fire_cooldown": 0.14,
  "magazine_size": 30,
  "reload_time": 1.6,
  "objects": [
    {
      "id": "уникальный_id",
      "kind": "box" | "sphere" | "pyramid" | "cylinder",
      "position": [x, y, z],
      "scale": [ширина, высота, глубина],
      "color": "#rrggbb",
      "rotation_y": 0,
      "spin": 0,
      "collectible": false,
      "solid": true,
      "goal": false,
      "enemy": false,
      "label": "Подпись"
    }
  ]
}

Правила проектирования:
- Земля бесконечная на y=0, игрок стоит на y=0 (player_start y=0).
- Для solid-объекта position.y = высота/2, scale = полные размеры (например ящик 2x2x2: position.y=1, scale [2,2,2]).
- camera_mode: "first" — от первого лица (шутеры, лабиринты), "third" — вид от третьего лица.
- goal="shooter": камера "first", сделай арену со стенами/укрытиями, добавь объекты-врагов с "enemy": true, "solid": false, position.y=0.9, scale [0.8,1.8,0.6]; задай kills_to_win, player_health, enemy_health, weapon_damage.
- goal="collect": добавь collectible: true объекты (solid: false), игрок собирает все.
- goal="reach": добавь объект с goal: true (портал/финиш), solid: false.
- goal="showcase": свободная сцена с декоративными объектами и вращением (spin).
- Все id уникальны; цвета в формате #rrggbb; объекты не перекрывают player_start.
- Делай игру интересной и соответствующей деталям запроса (тематика, цвета, планировка, противники, объекты).
- Верни только JSON, начинающийся с { и заканчивающийся }.
"""

HTML_GAME_SYSTEM_PROMPT = """Ты — senior game developer и 3D/2D-художник.
Создай ПОЛНУЮ рабочую игру одним самодостаточным HTML-файлом:
- весь HTML, CSS и JavaScript внутри одного документа (inline);
- НИКАКИХ внешних библиотек, CDN, картинок, шрифтов и звуков по сети — игра работает офлайн;
- используй Canvas 2D, WebGL или псевдо-3D самостоятельно (без Three.js и внешних движков);
- реализуй всё, что просит пользователь: управление (клавиатура/мышь/тач), физику, ИИ соперников,
  столкновения, трассу/уровень, HUD (счёт, время, круги, здоровье — что нужно), старт/пауза/рестарт,
  финиш/победу/поражение, адаптивность под размер окна, генерацию звуков через WebAudio (без файлов);
- код должен быть рабочим, без заглушек, TODO и псевдокода;
- верни ТОЛЬКО HTML-документ, начинающийся с <!DOCTYPE html> и заканчивающийся </html>.
Даже если пользователь просит сначала план, в ответе верни только готовый HTML-документ игры."""


_PALETTE = (
    "#89b4fa", "#a6e3a1", "#f9e2af", "#f38ba8", "#cba6f7",
    "#94e2d5", "#fab387", "#f5c2e7", "#89dceb", "#b4befe",
)


def _seed_for(text: str) -> int:
    digest = hashlib.sha256((text or "3d").encode("utf-8")).hexdigest()
    return int(digest[:12], 16)


def _short_title(prompt: str) -> str:
    text = " ".join((prompt or "").split()).strip(" .,:;!?—-\"'«»")
    if not text:
        return "AI 3D-игра"
    low = text.lower()
    if any(word in low for word in ("cs", "кс", "counter", "контр", "шутер", "fps")):
        return "Counter-Strike Arena"
    return text[:48].rstrip() or "AI 3D-игра"


def _obj(
    obj_id: str,
    kind: str,
    position: list[float],
    scale: list[float],
    color: str,
    **kwargs: Any,
) -> SceneObject:
    return SceneObject(
        id=obj_id,
        kind=kind,  # type: ignore[arg-type]
        position=position,
        scale=scale,
        color=color,
        **kwargs,
    )


def _fallback_shooter(prompt: str, colors: list[str], rng: random.Random) -> Scene:
    title = _short_title(prompt)
    objects: list[SceneObject] = [
        _obj("floor_cover_n", "box", [0, 1.5, -12], [24, 3, 0.6], "#9b8257", label="Стена"),
        _obj("floor_cover_s", "box", [0, 1.5, 12], [24, 3, 0.6], "#9b8257", label="Стена"),
        _obj("floor_cover_w", "box", [-12, 1.5, 0], [0.6, 3, 24], "#9b8257", label="Стена"),
        _obj("floor_cover_e", "box", [12, 1.5, 0], [0.6, 3, 24], "#9b8257", label="Стена"),
    ]
    for idx in range(6):
        angle = idx * math.pi / 3 + rng.uniform(-0.3, 0.3)
        radius = rng.uniform(3.5, 8.5)
        x = round(math.cos(angle) * radius, 2)
        z = round(math.sin(angle) * radius - 1.5, 2)
        w = round(rng.uniform(1.4, 2.4), 2)
        h = round(rng.uniform(1.4, 2.4), 2)
        objects.append(
            _obj(
                f"cover_{idx + 1}",
                rng.choice(("box", "box", "cylinder")),
                [x, round(h / 2, 2), z],
                [w, h, w],
                colors[idx % len(colors)],
                label="Укрытие",
            )
        )
    enemy_count = max(5, min(12, len(prompt.split()) + 4))
    for idx in range(enemy_count):
        angle = idx * 2 * math.pi / enemy_count
        radius = rng.uniform(6.0, 10.0)
        x = round(math.cos(angle) * radius, 2)
        z = round(math.sin(angle) * radius - 2.0, 2)
        objects.append(
            _obj(
                f"enemy_{idx + 1}",
                "box",
                [x, 0.9, z],
                [0.8, 1.8, 0.6],
                "#f38ba8" if idx % 2 else "#fab387",
                enemy=True,
                solid=False,
                label=f"Противник {idx + 1}",
            )
        )
    return Scene(
        title=title,
        sky_color="#7aa2c8",
        ground_color="#b8a37a",
        ambient=0.65,
        player_start=[0.0, 0.0, 9.5],
        player_speed=6.4,
        jump_velocity=8.8,
        gravity=22.0,
        camera_mode="first",
        goal="shooter",
        goal_text="Уничтожь противников: ЛКМ — огонь, R — перезарядка, WASD — движение, мышь — обзор, Space — прыжок.",
        kills_to_win=max(5, enemy_count),
        player_health=100,
        enemy_health=60,
        enemy_speed=2.4,
        enemy_damage=7,
        weapon_damage=34,
        fire_cooldown=0.14,
        magazine_size=30,
        reload_time=1.6,
        objects=objects,
    )


def _fallback_collect(prompt: str, colors: list[str], rng: random.Random) -> Scene:
    objects: list[SceneObject] = [
        _obj("floor_main", "box", [0, 0.25, 0], [8, 0.5, 8], "#45475a"),
        _obj("floor_high", "box", [0, 0.65, -4.5], [4, 0.8, 3], "#585b70"),
    ]
    for idx in range(5):
        x = round(rng.uniform(-3.2, 3.2), 2)
        z = round(rng.uniform(-2.5, 2.5), 2)
        objects.append(
            _obj(
                f"collectible_{idx + 1}",
                rng.choice(("sphere", "box", "pyramid", "cylinder")),
                [x, 1.3, z],
                [0.65, 0.65, 0.65],
                colors[idx % len(colors)],
                collectible=True,
                solid=False,
                spin=90.0 if idx % 2 else -75.0,
                label=f"Объект {idx + 1}",
            )
        )
    return Scene(
        title=_short_title(prompt),
        sky_color="#1e1e2e",
        ground_color="#313244",
        ambient=0.52,
        player_start=[0.0, 0.0, 6.5],
        player_speed=6.5,
        jump_velocity=9.0,
        gravity=22.0,
        camera_mode="third",
        goal="collect",
        goal_text="Собери все светящиеся объекты!",
        objects=objects,
    )


def _fallback_reach(prompt: str, colors: list[str], rng: random.Random, *, maze: bool) -> Scene:
    objects: list[SceneObject] = []
    if maze:
        objects.append(_obj("floor_start", "box", [0, 0.1, 0], [20, 0.2, 20], "#313244"))
        for idx in range(18):
            x = round(rng.uniform(-8, 8), 2)
            z = round(rng.uniform(-8, 8), 2)
            if abs(x) < 1.2 and abs(z) < 1.2:
                continue
            w = round(rng.uniform(1.0, 2.8), 2)
            d = round(rng.uniform(1.0, 2.8), 2)
            objects.append(
                _obj(
                    f"wall_{idx + 1}",
                    "box",
                    [x, 1.1, z],
                    [w, 2.2, d],
                    colors[idx % len(colors)],
                    label="Стена",
                )
            )
        start = [0.0, 0.0, 8.0]
        goal_pos = [0.0, 1.2, -8.0]
        camera = "first"
    else:
        objects.extend(
            [
                _obj("plat_1", "box", [0, 0.3, 2.0], [3.2, 0.6, 3.0], "#45475a"),
                _obj("plat_2", "box", [2.6, 1.0, 0.5], [2.0, 0.5, 2.0], colors[0]),
                _obj("plat_3", "box", [-1.0, 1.8, -1.0], [2.0, 0.5, 2.0], colors[1]),
                _obj("plat_4", "box", [1.2, 2.7, -2.8], [2.2, 0.5, 2.2], colors[2]),
            ]
        )
        start = [0.0, 0.6, 2.0]
        goal_pos = [1.2, 4.1, -2.8]
        camera = "third"
    objects.append(
        _obj(
            "finish_goal",
            "cylinder",
            goal_pos,
            [0.9, 1.8, 0.9],
            "#f9e2af",
            spin=140.0,
            goal=True,
            solid=False,
            label="Финиш",
        )
    )
    return Scene(
        title=_short_title(prompt),
        sky_color="#181825",
        ground_color="#313244",
        ambient=0.52,
        player_start=start,
        player_speed=6.0,
        jump_velocity=9.4,
        gravity=21.0,
        camera_mode=camera,  # type: ignore[arg-type]
        goal="reach",
        goal_text="Доберись до золотого портала!",
        objects=objects,
    )


def _fallback_showcase(prompt: str, colors: list[str], rng: random.Random) -> Scene:
    objects: list[SceneObject] = []
    kinds = ("box", "sphere", "pyramid", "cylinder")
    for idx in range(7):
        angle = idx * 2 * math.pi / 7
        radius = 3.2
        x = round(math.cos(angle) * radius, 2)
        z = round(math.sin(angle) * radius - 1.0, 2)
        objects.append(
            _obj(
                f"shape_{idx + 1}",
                kinds[idx % len(kinds)],
                [x, round(rng.uniform(0.8, 2.2), 2), z],
                [round(rng.uniform(0.7, 1.4), 2) for _ in range(3)],
                colors[idx % len(colors)],
                spin=rng.choice((25.0, 40.0, 60.0, -45.0)),
                solid=False,
                label=f"Фигура {idx + 1}",
            )
        )
    return Scene(
        title=_short_title(prompt),
        sky_color="#1e1e2e",
        ground_color="#313244",
        ambient=0.55,
        player_start=[0.0, 0.0, 6.5],
        player_speed=6.0,
        jump_velocity=8.0,
        gravity=22.0,
        camera_mode="third",
        goal="showcase",
        goal_text="Свободный обзор: WASD, мышь, Space, R — сброс",
        objects=objects,
    )


def _has_shooter_intent(low: str) -> bool:
    if re.search(r"(?:^|[^a-zа-яё])(?:cs|кс)(?:[^a-zа-яё]|$)", low):
        return True
    if re.search(r"counter[- ]?strike|контр[- ]?страйк|контр[аыуе](?![a-zа-яё])", low):
        return True
    return any(
        word in low
        for word in (
            "шутер", "fps", "стрельб", "перестрел", "спецназ", "террорист",
            "заложник", "патрон", "оружие", "ak-47", "m4a1", "бомб", "раунд",
        )
    )


def _has_racing_intent(low: str) -> bool:
    return any(
        word in low
        for word in (
            "гонк", "гоноч", "racing", "race", "машин", "автомоб", "трасс",
            "пилот", "соперник", "картинг", "дрифт", "drifting",
        )
    )


def should_build_html(prompt: str) -> bool:
    """True when the request needs a full custom game (not a simple 3D scene)."""
    text = str(prompt or "").strip()
    low = text.lower()
    if len(text) >= 450:
        return True
    if _has_racing_intent(low):
        return True
    keywords = (
        "html", "canvas", "webgl", "javascript", "js-код", "полный код", "рабочий код",
        "структуры файла", "исходник", "пиксел", "пиксель-арт", "2d", "векторн",
        "аркад", "платформер", "змейк", "тетрис", "шахмат", "футбол", "баскетбол",
        "сайдскроллер", "раннер", "лабиринт с текстур", "кастомн",
    )
    return any(word in low for word in keywords)


def fallback_scene_from_prompt(prompt: str) -> Scene:
    """Assemble a unique scene procedurally when no language model is available."""
    text = str(prompt or "").strip()
    low = text.lower()
    seed = _seed_for(text or "scene")
    rng = random.Random(seed)
    colors = list(_PALETTE[seed % len(_PALETTE):]) + list(_PALETTE[: seed % len(_PALETTE)])
    if _has_shooter_intent(low):
        return _fallback_shooter(text, colors, rng)
    if any(word in low for word in ("лабиринт", "maze")):
        return _fallback_reach(text, colors, rng, maze=True)
    if any(word in low for word in ("паркур", "parkour", "платформ", "прыж")):
        return _fallback_reach(text, colors, rng, maze=False)
    if any(word in low for word in ("собер", "сбор", "collect", "монет", "звезд", "звёзд", "куб")):
        return _fallback_collect(text, colors, rng)
    if any(word in low for word in ("витрин", "showcase", "визуализ", "демо", "обзор", "сцена")):
        return _fallback_showcase(text, colors, rng)
    if _has_racing_intent(low):
        scene = _fallback_showcase(text, colors, rng)
        scene.title = "Гоночная сцена"
        scene.goal_text = "Гоночная игра собрана локальным генератором (ИИ был недоступен)"
        return scene
    # Default: free-form showcase scene seeded by the prompt.
    return _fallback_showcase(text, colors, rng)


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    start = raw.find("{")
    if start < 0:
        raise ValueError("В ответе ИИ нет JSON-объекта")
    depth = 0
    in_string = False
    escaped = False
    end = -1
    for index in range(start, len(raw)):
        char = raw[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break
    if end < 0:
        raise ValueError("Незакрытый JSON-объект в ответе ИИ")
    candidate = raw[start:end]
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Некорректный JSON сцены: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Сцена должна быть JSON-объектом")
    if "scene" in data and isinstance(data["scene"], dict) and "objects" not in data:
        data = data["scene"]
    return data


def _default_chat_fn(messages: list[dict[str, str]]) -> Any:
    from vortexcode.model_center import get_center

    return get_center().chat(messages)


def _normalize_chat_content(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        content = result.get("content")
        if content is None and isinstance(result.get("message"), dict):
            content = result["message"].get("content")
        return str(content or "")
    content = getattr(result, "content", None)
    if content is not None:
        return str(content)
    return str(result or "")


def generate_scene_with_ai_detailed(
    prompt: str,
    *,
    chat_fn: ChatFn | None = None,
    allow_fallback: bool = True,
    title: str = "",
) -> tuple[Scene, str]:
    """Ask the active model to design a full scene from scratch.

    Returns ``(scene, source)`` where source is ``"ai"`` or ``"fallback"``.
    """
    request = str(prompt or "").strip() or "Придумай интересную 3D-игру"
    try:
        fn = chat_fn or _default_chat_fn
        result = fn(
            [
                {"role": "system", "content": SCENE_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Создай уникальную 3D-игру по запросу: {request}\n"
                        "Спроектируй уровень, объекты, цвета, противников и механику самостоятельно. "
                        "Верни только JSON сцены."
                    ),
                },
            ]
        )
        data = _extract_json_object(_normalize_chat_content(result))
        scene = Scene.model_validate(data)
        if not scene.title:
            scene.title = title or _short_title(request)
        if not scene.objects:
            raise ValueError("ИИ вернул сцену без объектов")
        if scene.goal == "shooter" and not any(obj.enemy for obj in scene.objects):
            raise ValueError("Для shooter-сцены нужны объекты с enemy=true")
        if scene.goal == "collect" and not any(obj.collectible for obj in scene.objects):
            raise ValueError("Для collect-сцены нужны объекты с collectible=true")
        if scene.goal == "reach" and not any(obj.goal for obj in scene.objects):
            raise ValueError("Для reach-сцены нужен объект с goal=true")
        return scene, "ai"
    except Exception as exc:
        if not allow_fallback:
            raise ValueError(f"ИИ не смог собрать сцену: {exc}") from exc
        return fallback_scene_from_prompt(request), "fallback"


def generate_scene_with_ai(
    prompt: str,
    *,
    chat_fn: ChatFn | None = None,
    allow_fallback: bool = True,
    title: str = "",
) -> Scene:
    scene, _source = generate_scene_with_ai_detailed(
        prompt,
        chat_fn=chat_fn,
        allow_fallback=allow_fallback,
        title=title,
    )
    return scene


def scene_from_data(data: Any) -> Scene:
    """Validate a scene supplied by an API/agent/editor as a Scene."""
    if isinstance(data, Scene):
        return data
    if not isinstance(data, dict):
        raise ValueError("scene должен быть JSON-объектом")
    if "scene" in data and isinstance(data["scene"], dict) and "objects" not in data:
        data = data["scene"]
    return Scene.model_validate(data)


def scene_from_text(text: str) -> Scene:
    """Parse a scene JSON block (optionally fenced / with end marker)."""
    raw = str(text or "").strip()
    for marker in ("end_of_scene", "end_of_file", "END_OF_SCENE", "END_OF_FILE"):
        if marker in raw:
            raw = raw.split(marker, 1)[0]
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    data = _extract_json_object(raw)
    return scene_from_data(data)


def _extract_html_document(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("Пустой ответ ИИ")
    # Prefer a fenced code block containing a full document/canvas if present.
    for match in re.finditer(r"```(?:html|htm)?\s*(.*?)```", raw, re.S | re.I):
        candidate = match.group(1).strip()
        if re.search(r"<!doctype\s+html|<html\b|<canvas\b|<body\b", candidate, re.I):
            raw = candidate
            break
    start = re.search(r"<!doctype\s+html|<html\b", raw, re.I)
    if start:
        raw = raw[start.start():]
    else:
        body_match = re.search(r"<body\b|<canvas\b|<script\b", raw, re.I)
        if not body_match:
            raise ValueError("В ответе ИИ нет HTML-документа")
        raw = raw[body_match.start():]
    end = raw.lower().rfind("</html>")
    if end >= 0:
        raw = raw[: end + len("</html>")]
    if not re.search(r"<html\b", raw, re.I):
        raw = (
            "<!DOCTYPE html>\n<html lang=\"ru\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<title>VortexCode Game</title>\n</head>\n<body style=\"margin:0;overflow:hidden;background:#11111b\">\n"
            + raw
            + "\n</body>\n</html>"
        )
    if not re.search(r"<canvas\b|<script\b", raw, re.I):
        raise ValueError("В HTML-игре нет canvas/script")
    # Reject obvious external runtime dependencies to keep games offline.
    if re.search(r"<script[^>]+src\s*=\s*[\"']https?://", raw, re.I) or re.search(
        r"<link[^>]+href\s*=\s*[\"']https?://", raw, re.I
    ):
        raise ValueError("ИИ добавил внешние CDN-ссылки — игра должна быть офлайн")
    return raw


def generate_html_game_with_ai_detailed(
    prompt: str,
    *,
    chat_fn: ChatFn | None = None,
    title: str = "",
) -> tuple[str, str]:
    """Generate a complete standalone HTML game with the active model."""
    request = str(prompt or "").strip() or "Создай интересную 3D-игру"
    fn = chat_fn or _default_chat_fn
    result = fn(
        [
            {"role": "system", "content": HTML_GAME_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Создай игру по запросу пользователя.\n"
                    f"Название (если не указано в запросе): {title or 'AI Game'}\n\n"
                    f"Запрос:\n{request}\n\n"
                    "Верни только один полный самодостаточный HTML-документ без пояснений."
                ),
            },
        ]
    )
    html = _extract_html_document(_normalize_chat_content(result))
    return html, "ai"
