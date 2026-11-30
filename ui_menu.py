# ui_menu.py — стильное CLI-меню с ASCII-логотипом.
#
# Установка зависимостей:
#     pip install rich pillow

from __future__ import annotations

import random
import time
from pathlib import Path

from PIL import Image, ImageOps
from rich import box
from rich.align import Align
from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.prompt import Prompt
from rich.text import Text

__all__ = ["image_to_ascii", "run_ui"]

console = Console()

BASE_DIR = Path(__file__).resolve().parent
LOGO_PATH = BASE_DIR / "logo.png"
ASCII_CHARS = "█▓▒░ "

_FALLBACK_LOGO = "\n".join(
    [
        "██╗  ██╗ █████╗ ██████╗ ███╗   ██╗███████╗███████╗███████╗",
        "██║  ██║██╔══██╗██╔══██╗████╗  ██║██╔════╝██╔════╝██╔════╝",
        "███████║███████║██████╔╝██╔██╗ ██║█████╗  ███████╗███████╗",
        "██╔══██║██╔══██║██╔══██╗██║╚██╗██║██╔══╝  ╚════██║╚════██║",
        "██║  ██║██║  ██║██║  ██║██║ ╚████║███████╗███████║███████║",
        "╚═╝  ╚═╝╚═╝  ╚═╝╚═╝  ╚═╝╚═╝  ╚═══╝╚══════╝╚══════╝╚══════╝",
    ]
)

_QUOTES = [
    (
        "Программы должны писаться так, чтобы их могли читать люди, "
        "и только между прочим — чтобы их могли исполнять машины.",
        "Харольд Абельсон",
    ),
    ("Преждевременная оптимизация — корень всех зол.", "Дональд Кнут"),
    ("Простота — залог надёжности.", "Эдсгер Дейкстра"),
    (
        "Любой дурак может написать код, который поймёт компьютер. "
        "Хорошие программисты пишут код, который поймут люди.",
        "Мартин Фаулер",
    ),
    (
        "Отладка вдвое сложнее написания кода. Если ты пишешь код настолько умно, "
        "насколько можешь, ты по определению не сможешь его отладить.",
        "Брайан Керниган",
    ),
    (
        "Всегда пиши код так, будто сопровождать его будет склонный к насилию психопат, "
        "который знает, где ты живёшь.",
        "Джон Вудс",
    ),
    ("Работает — не трогай.", "Народная мудрость"),
    ("Если с первого раза не получилось — назови это версией 1.0.", "Неизвестный автор"),
]


def image_to_ascii(image_path: str | Path, width: int = 60) -> str:
    """Открывает изображение и превращает его в ASCII-строку."""
    if width < 1:
        raise ValueError("width должен быть больше нуля")

    with Image.open(image_path) as source:
        image = source.convert("RGBA")
        background = Image.new("RGBA", image.size, (255, 255, 255, 255))
        image = Image.alpha_composite(background, image).convert("L")

    image = ImageOps.autocontrast(image)
    aspect_ratio = image.height / image.width
    height = max(1, int(width * aspect_ratio * 0.45))
    resample = getattr(Image, "Resampling", Image).LANCZOS
    image = image.resize((width, height), resample=resample)

    pixels = list(image.getdata())
    last_index = len(ASCII_CHARS) - 1
    rows = []
    for y in range(height):
        row = pixels[y * width : (y + 1) * width]
        rows.append("".join(ASCII_CHARS[pixel * last_index // 255] for pixel in row))

    return "\n".join(rows)


def _logo_width() -> int:
    return max(60, min(80, console.width - 8))


def _load_logo() -> str:
    try:
        return image_to_ascii(LOGO_PATH, width=_logo_width())
    except (OSError, ValueError):
        return _FALLBACK_LOGO


def _render_header(logo: str) -> None:
    console.print()
    console.print(Align.center(Text(logo, style="cyan")))
    console.print(Align.center(Text("ТЕРМИНАЛЬНЫЙ ХАРНЕС-АГЕНТ", style="dim cyan")))
    console.print()


def _build_menu() -> Panel:
    menu = Text()
    items = [
        ("1", "Сгенерировать идею для пет-проекта", "bright_white"),
        ("2", "Показать случайную цитату про программирование", "bright_white"),
        ("3", "Запустить фейковый прогресс-бар («компиляция вайба»)", "bright_white"),
        ("4", "Выход", "dim"),
    ]

    for index, (key, label, style) in enumerate(items):
        menu.append(f" {key} ", style="bold black on cyan")
        menu.append(f"  {label}", style=style)
        if index < len(items) - 1:
            menu.append("\n\n")

    return Panel(
        menu,
        title=Text(" ГЛАВНОЕ МЕНЮ ", style="bold black on cyan"),
        subtitle=Text("выбери пункт и нажми Enter", style="dim"),
        border_style="cyan",
        box=box.ROUNDED,
        padding=(1, 3),
    )


def _wait_for_enter() -> None:
    console.print()
    console.print(Align.center(Text("Нажми Enter, чтобы вернуться в меню", style="dim")))
    console.input("")


def _show_result(title: str, body: Text) -> None:
    panel = Panel(
        body,
        title=Text(f" {title} ", style="bold black on cyan"),
        border_style="cyan",
        box=box.ROUNDED,
        padding=(1, 3),
    )
    console.print(Align.center(panel))
    _wait_for_enter()


def _make_idea() -> Text:
    adjectives = [
        "умный",
        "ленивый",
        "космический",
        "квантовый",
        "уютный",
        "бюрократический",
        "подозрительно полезный",
        "кофейный",
        "ночной",
        "одноразовый",
    ]
    nouns = [
        "трекер",
        "генератор",
        "менеджер",
        "симулятор",
        "антисоветчик",
        "органайзер",
        "компилятор",
        "бот",
        "дашборд",
        "планировщик",
    ]
    purposes = [
        "для прокрастинации",
        "для котиков",
        "для мемов",
        "для сна",
        "для холодильника",
        "для поиска смысла",
        "для комнатных растений",
        "для общения с git-ом",
        "для подбора носков",
        "для учёта несуществующих дедлайнов",
    ]
    features = [
        "с голосовым управлением на нервах",
        "с интеграцией в Telegram через костыли",
        "с машинным обучением на трёх примерах",
        "с тёмной темой и светлой печалью",
        "с экспортом в CSV, потому что так надо",
        "с блокчейном, куда же без него",
        "с офлайн-режимом и онлайн-оправданиями",
        "с автоматическим написанием README",
        "с CLI, который отвечает сарказмом",
        "с рейтингом полезности от «ну такое» до «гениально»",
    ]
    stacks = [
        "Python + FastAPI",
        "Python + Rich",
        "Python + SQLite",
        "Python + asyncio",
        "Python + Telegram Bot API",
        "Python + чуть-чуть магии",
    ]
    madness_levels = ["лёгкий", "средний", "«а почему бы и нет»", "космический"]

    name = f"{random.choice(adjectives)} {random.choice(nouns)} {random.choice(purposes)}"

    body = Text()
    body.append("Название: ", style="bold cyan")
    body.append(name.capitalize() + "\n\n", style="bold bright_white")
    body.append("Суть: ", style="bold cyan")
    body.append(random.choice(features).capitalize() + ".\n", style="bright_white")
    body.append("Стек: ", style="bold cyan")
    body.append(random.choice(stacks) + "\n", style="bright_white")
    body.append("Уровень безумия: ", style="bold cyan")
    body.append(random.choice(madness_levels) + "\n", style="magenta")
    body.append("\nГлавное — начать. Потом можно и забросить.", style="dim italic")
    return body


def _make_quote() -> Text:
    quote, author = random.choice(_QUOTES)
    body = Text(justify="center")
    body.append(f"«{quote}»\n\n", style="italic bright_white")
    body.append(f"— {author}", style="bold cyan")
    return body


def _run_compile_vibe() -> None:
    stages = [
        (0, "Компиляция вайба"),
        (20, "Линковка реальности"),
        (45, "Оптимизация кармы"),
        (70, "Прогрев кофе"),
        (90, "Финальная полировка"),
    ]

    console.print()
    console.print(Align.center(Text("Инициализация вайб-компилятора...", style="bold cyan")))
    console.print()

    progress = Progress(
        SpinnerColumn(style="cyan"),
        TextColumn("[bold bright_white]{task.description}"),
        BarColumn(
            bar_width=None,
            complete_style="cyan",
            finished_style="green",
            pulse_style="cyan",
        ),
        TextColumn("[bold]{task.percentage:>3.0f}%"),
        console=console,
    )

    with progress:
        task = progress.add_task(stages[0][1], total=100)
        while not progress.finished:
            completed = progress.tasks[task].completed
            for threshold, label in stages:
                if completed >= threshold:
                    progress.update(task, description=label)
            progress.advance(task, random.randint(1, 4))
            time.sleep(random.uniform(0.02, 0.06))

    body = Text()
    body.append("Вайб успешно скомпилирован.\n", style="bold green")
    body.append("Ошибок: 0. Предупреждений: бесконечность.", style="dim")
    _show_result("РЕЗУЛЬТАТ КОМПИЛЯЦИИ", body)


def run_ui() -> None:
    """Запускает главное меню."""
    logo = _load_logo()

    try:
        while True:
            console.clear()
            _render_header(logo)
            console.print(Align.center(_build_menu()))
            console.print()

            choice = Prompt.ask(
                "[bold cyan]Твой выбор[/]",
                choices=["1", "2", "3", "4"],
                default="1",
                show_choices=False,
                console=console,
            )

            if choice == "4":
                console.clear()
                goodbye = Panel(
                    Text(
                        "Сессия завершена.\nДо встречи в терминале.",
                        justify="center",
                        style="bold cyan",
                    ),
                    border_style="cyan",
                    box=box.ROUNDED,
                    padding=(1, 6),
                )
                console.print(Align.center(goodbye))
                break

            console.clear()
            if choice == "1":
                _show_result("ИДЕЯ ДЛЯ ПЕТ-ПРОЕКТА", _make_idea())
            elif choice == "2":
                _show_result("ЦИТАТА ПРО ПРОГРАММИРОВАНИЕ", _make_quote())
            elif choice == "3":
                _run_compile_vibe()
    except (KeyboardInterrupt, EOFError):
        console.print("\n[dim]Выход. Хорошего дня![/]")


if __name__ == "__main__":
    run_ui()


# ─────────────────────────────────────────────────────────────────────────────
# Как подключить к главному файлу проекта (например, main.py):
#
#     from ui_menu import run_ui
#
#     if __name__ == "__main__":
#         run_ui()
#
# Положи logo.png рядом с ui_menu.py (в корень проекта).
# Если logo.png не найден — модуль автоматически покажет ASCII-заглушку.
# ─────────────────────────────────────────────────────────────────────────────
