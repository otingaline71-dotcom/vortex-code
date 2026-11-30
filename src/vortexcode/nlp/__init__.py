"""NLP-списки и простой классификатор намерений для VortexCode.

Позволяет сопоставить свободную фразу пользователя с известным намерением
(командой плагина или встроенной командой), чтобы запускать нужное действие
одной фразой, например: «построй проект ev3» -> `ev3 build demo`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = ["Intent", "NLPLists", "classify"]


@dataclass
class Intent:
    name: str
    keywords: list[str] = field(default_factory=list)
    command: str | None = None  # команда vortex, которую стоит запустить
    example: str = ""


class NLPLists:
    """Списки ключевых слов по намерениям (НЛП)."""

    def __init__(self) -> None:
        self.intents: list[Intent] = [
            Intent(
                name="ev3_new",
                keywords=[
                    "создать проект ev3",
                    "создай проект ev3",
                    "новый проект ev3",
                    "новый ev3",
                    "ev3 new",
                    "скелет ev3",
                    "создать ev3",
                    "создай ev3",
                    "проект ev3",
                ],
                command="ev3 new {name}",
                example="создай проект ev3 demo",
            ),
            Intent(
                name="ev3_build",
                keywords=[
                    "собери ev3",
                    "сборка ev3",
                    "собрать проект ev3",
                    "собери проект ev3",
                    "собери проект",
                    "построй ev3",
                    "построй проект ev3",
                    "собрать ev3",
                    "постройку ev3",
                    "ev3 build",
                    "сборка проекта ev3",
                ],
                command="ev3 build {name}",
                example="собери проект ev3 demo",
            ),
            Intent(
                name="ev3_deploy",
                keywords=[
                    "залей ev3",
                    "загрузи ev3",
                    "разверни ev3",
                    "развернуть ev3",
                    "отправь на робота",
                    "отправь ev3 на робота",
                    "залил ev3",
                    "залить ev3",
                    "ev3 deploy",
                    "залить на робота",
                ],
                command="ev3 deploy {name}",
                example="залей ev3 demo на робота",
            ),
            Intent(
                name="ev3_setup",
                keywords=[
                    "настрой ev3",
                    "настройку ev3",
                    "включи плагин ev3",
                    "установи ev3",
                    "установка ev3",
                    "подготовь ev3",
                    "настроить ev3",
                    "ev3 setup",
                    "включить ev3",
                ],
                command="ev3 setup",
                example="настрой ev3",
            ),
            Intent(
                name="plugins_list",
                keywords=[
                    "список плагинов",
                    "какие плагины",
                    "plugins list",
                    "покажи плагины",
                    "плагины список",
                    "какие есть плагины",
                ],
                command="plugins list",
                example="список плагинов",
            ),
            Intent(
                name="plugins_reload",
                keywords=[
                    "перезагрузи плагины",
                    "обнови плагины",
                    "plugins reload",
                    "перезагрузка плагинов",
                ],
                command="plugins reload",
                example="перезагрузи плагины",
            ),
            Intent(
                name="update",
                keywords=[
                    "обнови vortex",
                    "обновление кода",
                    "обнови код",
                    "update",
                    "свежий код",
                    "обновление vortex",
                    "обновить код",
                    "обновить vortex",
                ],
                command="update",
                example="обнови vortex",
            ),
            Intent(
                name="shell",
                keywords=[
                    "открой оболочку",
                    "запусти вортекс",
                    "shell",
                    "интерактив",
                    "запусти оболочку",
                ],
                command="shell",
                example="запусти vortex",
            ),
        ]

    def get(self, name: str) -> Intent | None:
        for intent in self.intents:
            if intent.name == name:
                return intent
        return None


_nlp_lists = NLPLists()


def classify(text: str) -> tuple[str | None, float, dict[str, Any]]:
    """Классифицирует фразу по намерению.

    Возвращает (имя_намерения, уверенность, метаданные).
    Если ничего не найдено — (None, 0.0, {}).
    """
    low = (text or "").lower()
    best: Intent | None = None
    best_score = 0.0
    for intent in _nlp_lists.intents:
        score = 0.0
        matched = 0
        for kw in intent.keywords:
            if kw in low:
                matched += 1
                score += 1.0
        if matched and score > best_score:
            best = intent
            best_score = score
    if best is None:
        return None, 0.0, {}
    # Уверенность: доля совпавших ключевых слов от числа слов фразы
    words = [w for w in low.split() if w]
    conf = min(1.0, best_score / max(1, len(words)))
    return best.name, conf, {
        "intent": best.name,
        "command": best.command,
        "example": best.example,
        "matched_keywords": best.keywords,
    }


def nlp_lists() -> NLPLists:
    return _nlp_lists
