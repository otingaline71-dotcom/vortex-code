"""Detect conversational requests that must not trigger file-writing tools."""

from __future__ import annotations

import re

_GREETING = re.compile(
    r"^(?:прив(?:ет(?:ик)?|е)?|здравствуй(?:те)?|здрасте|добрый (?:день|вечер)|доброе утро|"
    r"доброго времени суток|hello|hi|hey|хай|ку|салют|как дела|как ты|how are you|"
    r"спасибо|благодарю|пока|до свидания)[!?., )…]*$",
    re.IGNORECASE,
)
_GENERAL = (
    "что ты умеешь",
    "что умеешь",
    "что ты можешь",
    "кто ты",
    "как тебя зовут",
    "расскажи о себе",
    "чем ты можешь помочь",
    "чем помочь",
    "what can you do",
    "who are you",
    "tell me about yourself",
)
_TASK_MARKERS = (
    "создай", "сделай", "напиши", "исправь", "измени", "удали", "файл", "код",
    "скрипт", "программ", "python", "javascript", "docx", "xlsx", "pptx",
    "csv", "pdf", "установи", "скачай", "запусти", "проверь", "найди",
    "открой", "edit", "write_file", "sandbox", "бот", "telegram", "напомин",
    "сгенерируй", "перепиши", "добавь", "реализуй", "сверстай", "оптимизируй",
)


def is_conversational_request(text: str) -> bool:
    """True for greetings/identity/general questions with no file/code task."""

    raw = (text or "").strip()
    if not raw or raw.startswith("/"):
        return False
    low = raw.lower()
    if _GREETING.match(low):
        return True
    if any(phrase in low for phrase in _GENERAL):
        return not any(marker in low for marker in _TASK_MARKERS)
    if low.endswith("?") and len(low.split()) <= 14:
        return not any(marker in low for marker in _TASK_MARKERS)
    return False


_NEW_FILE_ACTIONS = ("создай", "сделай", "напиши", "сгенерируй", "реализуй", "сверстай")
_NEW_FILE_OBJECTS = (
    "калькулятор", "программ", "скрипт", "бот", "игр", "сайт", "прилож", "парсер",
    "таймер", "напомин", "модуль", "утилит", "конвертер", "переводчик", "todo",
)
_EDIT_FILE_MARKERS = (
    "исправь", "измени", "отредактируй", "в файле", "этот файл", "существующ",
    "generated_code", "допиши", "удали строк",
)


def is_new_file_request(text: str) -> bool:
    """True when the user asks for a NEW program/file, not an edit of the open file."""

    low = (text or "").strip().lower()
    if not low:
        return False
    if any(marker in low for marker in _EDIT_FILE_MARKERS):
        return False
    return any(action in low for action in _NEW_FILE_ACTIONS) and any(
        obj in low for obj in _NEW_FILE_OBJECTS
    )


def suggested_filename(text: str) -> str:
    low = (text or "").lower()
    mapping = (
        ("калькулятор", "calculator.py"),
        ("бот", "telegram_bot.py"),
        ("игр", "game.py"),
        ("парсер", "parser.py"),
        ("таймер", "timer.py"),
        ("напомин", "reminder.py"),
        ("конвертер", "converter.py"),
        ("переводчик", "translator.py"),
        ("сайт", "index.html"),
    )
    for needle, filename in mapping:
        if needle in low:
            return filename
    return ""
