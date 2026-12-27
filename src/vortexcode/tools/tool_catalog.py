"""Central Tool Registry for VortexCode.

Single source of truth for the commands the agent can actually execute.
The same list is:
  * rendered into the LLM system prompt (so the model *sees* the tools), and
  * used by `/tools` and `/tools check` in the TUI.

Every entry maps to a real handler in ``VortexEnv._dispatch_core_command`` /
plugin dispatcher; unrecognised names fall through to the Linux shell, but the
tools below are the supported, documented surface.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    group: str
    usage: str
    desc: str


# Ordered by task frequency. Keep descriptions terse — they go into the prompt.
TOOL_SPECS: tuple[ToolSpec, ...] = (
    # --- Documents ---
    ToolSpec("make_docx", "Документы", 'make_docx "<path.docx>"\\n<markdown>\\nend_of_docx',
             "Создать Word из Markdown (# заголовки, - списки, | таблицы |)."),
    ToolSpec("make_xlsx", "Документы", 'make_xlsx "<path.xlsx>"\\n<markdown>\\nend_of_xlsx',
             "Создать Excel. `## Лист` — новый лист, pipe-таблицы; `=A1*2` — формула; `chart: bar <имя>` — диаграмма."),
    ToolSpec("make_pptx", "Документы", 'make_pptx "<path.pptx>"\\n<markdown>\\nend_of_pptx',
             "Создать PowerPoint. `## Слайд`, `- пункт`, таблицы, `image: <файл>`, `notes: <текст>`."),
    ToolSpec("make_csv", "Документы", 'make_csv "<path.csv>" [--tsv]\\n<markdown>\\nend_of_csv',
             "Создать CSV/TSV из pipe-таблиц."),
    ToolSpec("make_pdf", "Документы", 'make_pdf "<path.pdf>"\\n<markdown>\\nend_of_pdf',
             "Создать PDF из Markdown (через DOCX + LibreOffice)."),
    ToolSpec("read_document", "Документы", 'read_document "<path>"',
             "Извлечь текст из PDF/DOCX/XLSX/PPTX/ODT/RTF/CSV/текста."),
    ToolSpec("office_convert", "Документы", 'office_convert "<in>" "<out|формат>"',
             "Конвертация Office: doc→docx, xls→xlsx, ppt→pptx, любой→pdf (LibreOffice)."),
    # --- PDF ---
    ToolSpec("pdf_info", "PDF", 'pdf_info "<file.pdf>"', "Страницы, размер, метаданные PDF."),
    ToolSpec("pdf_text", "PDF", 'pdf_text "<file.pdf>" [страницы] [--tables]', "Извлечь текст/таблицы из PDF."),
    ToolSpec("pdf_merge", "PDF", 'pdf_merge "<out.pdf>" "<a.pdf>" "<b.pdf>" ...', "Объединить PDF."),
    ToolSpec("pdf_split", "PDF", 'pdf_split "<file.pdf>" [out_dir]', "Разделить PDF постранично."),
    ToolSpec("pdf_extract", "PDF", 'pdf_extract "<file.pdf>" <1-3,5> [out.pdf]', "Оставить выбранные страницы."),
    ToolSpec("pdf_remove", "PDF", 'pdf_remove "<file.pdf>" <1-3,5> [out.pdf]', "Удалить выбранные страницы."),
    ToolSpec("pdf_rotate", "PDF", 'pdf_rotate "<file.pdf>" <90|180|270> [страницы] [out.pdf]', "Повернуть страницы."),
    ToolSpec("pdf_annotate", "PDF", 'pdf_annotate "<file.pdf>" <стр> "<текст>" [out.pdf]', "Добавить текстовую аннотацию."),
    ToolSpec("pdf_to_docx", "PDF", 'pdf_to_docx "<file.pdf>" [out.docx]', "PDF → Word."),
    ToolSpec("docx_to_pdf", "PDF", 'docx_to_pdf "<file.docx>" [out.pdf]', "Word → PDF."),
    # --- Files ---
    ToolSpec("write_file", "Файлы", 'write_file "<path>"\\n<content>\\nend_of_file',
             "Создать/перезаписать текстовый файл, скрипт или код."),
    ToolSpec("open", "Файлы", 'open "<path>" [line]', "Открыть файл и показать окно строк."),
    ToolSpec("edit", "Файлы", 'edit <start>:<end>\\n<new_code>\\nend_of_edit', "Заменить диапазон строк открытого файла."),
    ToolSpec("insert", "Файлы", 'insert <line>\\n<code>\\nend_of_insert', "Вставить строки в открытый файл."),
    ToolSpec("str_replace_editor", "Файлы", 'str_replace_editor "<path>"\\n<old>\\n---\\n<new>\\nend_of_replace',
             "Точечная замена фрагмента по тексту."),
    ToolSpec("find_file", "Файлы", 'find_file "<шаблон>"', "Найти файлы по имени/маске."),
    ToolSpec("search_file", "Файлы", 'search_file "<термин>" "<path>"', "Поиск по содержимому файла."),
    ToolSpec("search_dir", "Файлы", 'search_dir "<термин>" [dir]', "Рекурсивный поиск по каталогу."),
    ToolSpec("filemap", "Файлы", 'filemap "<file>"', "Карта классов/функций файла."),
    ToolSpec("cd", "Файлы", 'cd "<dir>"', "Сменить рабочую директорию."),
    ToolSpec("attach_file", "Файлы", 'attach_file "<path|url>"', "Прикрепить файл/URL к контексту."),
    ToolSpec("list_attachments", "Файлы", "list_attachments", "Список прикреплённых файлов."),
    # --- Computer Use / Desktop ---
    ToolSpec("computer_status", "Компьютер", "computer_status", "Показать backend'ы скриншотов/мыши/клавиатуры, TTL и бэкапы."),
    ToolSpec("screenshot", "Компьютер", "screenshot [path]", "Сделать скриншот экрана (Wayland portal / X11 tool) и прикрепить его как изображение."),
    ToolSpec("screen_size", "Компьютер", "screen_size", "Размер экрана в пикселях."),
    ToolSpec("mouse_position", "Компьютер", "mouse_position", "Позиция собственной виртуальной мыши агента."),
    ToolSpec("mouse_move", "Компьютер", "mouse_move <x> <y>", "Переместить курсор мыши (спросит разрешение в верхнем окне)."),
    ToolSpec("mouse_click", "Компьютер", "mouse_click <x> <y> [left|right|middle]", "Клик мышью в координатах (спросит разрешение)."),
    ToolSpec("mouse_double_click", "Компьютер", "mouse_double_click <x> <y>", "Двойной клик мышью."),
    ToolSpec("mouse_right_click", "Компьютер", "mouse_right_click <x> <y>", "Правый клик мышью."),
    ToolSpec("mouse_drag", "Компьютер", "mouse_drag <x1> <y1> <x2> <y2> [left|right|middle]", "Перетаскивание мышью."),
    ToolSpec("mouse_scroll", "Компьютер", "mouse_scroll <up|down> [amount]", "Прокрутка колеса мыши."),
    ToolSpec("type_text", "Компьютер", 'type_text "<text>"', "Напечатать текст с клавиатуры в активное окно."),
    ToolSpec("key_press", "Компьютер", "key_press <Return|ctrl+c|...>", "Нажать клавишу или комбинацию."),
    ToolSpec("hotkey", "Компьютер", "hotkey <ctrl+alt+t>", "Нажать горячую комбинацию клавиш."),
    ToolSpec("set_wallpaper", "Компьютер", 'set_wallpaper "<image path>"', "Установить обои GNOME с бэкапом настроек на 24 часа."),
    ToolSpec("wallpaper_status", "Компьютер", "wallpaper_status", "Текущие настройки обоев и активные бэкапы."),
    ToolSpec("wallpaper_restore", "Компьютер", "wallpaper_restore <backup_id>", "Восстановить обои из бэкапа (бэкап расходуется)."),
    ToolSpec("computer_backups", "Компьютер", "computer_backups", "Список бэкапов с TTL и временем истечения."),
    ToolSpec("computer_cleanup", "Компьютер", "computer_cleanup", "Удалить просроченные/использованные бэкапы."),
    # --- GitHub / IDE ---
    ToolSpec("repo_clone", "GitHub", 'repo_clone "https://github.com/owner/repo" [name]', "Клонировать GitHub-репозиторий в проект и добавить файлы в контекст."),
    ToolSpec("repo_status", "GitHub", 'repo_status "<path>"', "Статус git-репозитория."),
    ToolSpec("repo_files", "GitHub", 'repo_files "<path>"', "Список файлов репозитория."),
    ToolSpec("repo_pull", "GitHub", 'repo_pull "<path>"', "git pull --ff-only."),
    ToolSpec("repo_install", "GitHub", 'repo_install "<path>"', "Установить зависимости проекта."),
    ToolSpec("repo_test", "GitHub", 'repo_test "<path>"', "Запустить тесты проекта."),
    ToolSpec("repo_context", "GitHub", 'repo_context "<path>"', "Добавить файлы проекта в контекст."),
    ToolSpec("repo_open", "GitHub", 'repo_open "<path>"', "Открыть папку проекта в файловом менеджере."),
    ToolSpec("editor_open", "GitHub", 'editor_open "<path>"', "Открыть единственное окно Tkinter-редактора."),
    # --- 3D Games / WebGL ---
    ToolSpec("make_3d_game", "3D", 'make_3d_game "<название>" [описание]\\n<JSON сцены>\\nend_of_scene',
             "Создать уникальную 3D-игру (WebGL) без шаблонов: ИИ сам проектирует сцену JSON (objects, враги, цель) или передаёт --scene-file."),
    ToolSpec("list_3d_games", "3D", "list_3d_games", "Список созданных 3D-игр."),
    ToolSpec("run_3d_game", "3D", "run_3d_game <slug>", "Запустить 3D-игру в браузере."),
    ToolSpec("open_3d_editor", "3D", "open_3d_editor [port]", "Открыть веб-редактор 3D-игр (/3d)."),
    ToolSpec("delete_3d_game", "3D", "delete_3d_game <slug>", "Удалить 3D-игру."),
    # --- Release / Containers ---
    ToolSpec(
        "docker_gate",
        "Проверка",
        "docker_gate [--workspace <dir>] [--engine docker|podman] [--keep-image] [--timeout <sec>]",
        "Чистый Docker/Podman-гейт: сборка образа, тесты в контейнере, автоочистка контейнера/логов/образа.",
    ),
    # --- Verification ---
    ToolSpec("sandbox_test", "Проверка", 'sandbox_test ["<file>"]', "Песочница: AST + прогон теста."),
    ToolSpec("verify_output", "Проверка", 'verify_output "<file>"', "Проверить, что файл создан и не пуст."),
    ToolSpec("harness_verify", "Проверка", 'harness_verify ["<test_cmd>"]', "Полная harness-верификация."),
    ToolSpec("submit", "Проверка", 'submit "<итог: путь|байты|строки|проверено>"', "Завершить задачу с итогом."),
    # --- System / Linux ---
    ToolSpec("shell", "Система", 'ls -la\\npython script.py\\nmkdir -p out', "Любая команда Linux-терминала. НЕ пиши префикс `shell` — сразу команду."),
    ToolSpec("session_open", "Система", 'session_open <id> "<cmd>"', "Интерактивная долгоживущая сессия."),
    ToolSpec("session_send", "Система", 'session_send <id> "<input>"', "Отправить ввод в сессию."),
    ToolSpec("session_read", "Система", "session_read <id>", "Прочитать вывод сессии."),
    ToolSpec("session_close", "Система", "session_close <id>", "Закрыть сессию."),
    ToolSpec("web_search", "Система", 'web_search "<запрос>"', "Поиск в интернете."),
    ToolSpec("web_read", "Система", 'web_read "<url>"', "Прочитать веб-страницу."),
    ToolSpec("web_check", "Система", 'web_check "<url>"', "Проверить URL: HTTP-статус, тип, размер файла."),
    ToolSpec("web_download", "Система", 'web_download "<url>" [папка|файл]', "Скачать файл из интернета на диск."),
    # --- MCP (Model Context Protocol, включая SSH-транспорт) ---
    ToolSpec("mcp_list", "MCP", "mcp_list", "Список MCP-серверов и доступных инструментов (SSH/stdio)."),
    ToolSpec("mcp_connect", "MCP", 'mcp_connect [сервер]', "Подключить настроенные MCP-серверы (в т.ч. по SSH)."),
    ToolSpec("mcp_call", "MCP", 'mcp_call "<сервер>.<инструмент>" \'{"arg":"value"}\'', "Вызвать инструмент MCP-сервера."),
    # --- Lean / cyber (optional) ---
    ToolSpec("lean_check", "Lean", 'lean_check "<file.lean>"', "Проверка Lean 4."),
    ToolSpec("vuln_scan", "Cyber", 'vuln_scan "<path>"', "Аудит уязвимостей/секретов."),
    ToolSpec("flag_scan", "Cyber", 'flag_scan "<path|строка>"', "Поиск флагов/паттернов."),
)

_TOOLS_BY_NAME = {t.name: t for t in TOOL_SPECS}
_PROMPT_MARKER = "ИНСТРУМЕНТЫ (Tool Registry)"


def tool_names() -> set[str]:
    return set(_TOOLS_BY_NAME)


def get_tool(name: str) -> ToolSpec | None:
    return _TOOLS_BY_NAME.get(name)


def tools_by_group() -> dict[str, list[ToolSpec]]:
    groups: dict[str, list[ToolSpec]] = {}
    for spec in TOOL_SPECS:
        groups.setdefault(spec.group, []).append(spec)
    return groups


def render_tools_prompt() -> str:
    """Compact prompt block that makes the real tools visible to the model."""
    lines = [
        _PROMPT_MARKER + " — эти команды РЕАЛЬНО доступны через блок ``` ... ```:",
        "Формат вызова (всегда внутри ``` блок, одна команда, без служебных заголовков):",
        "```",
        'make_docx "report.docx"',
        "# Заголовок",
        "Текст",
        "end_of_docx",
        "```",
        "Доступные инструменты:",
    ]
    for group, specs in tools_by_group().items():
        names = ", ".join(f"`{s.name}`" for s in specs)
        lines.append(f"- {group}: {names}")
    try:
        from vortexcode.mcp import get_mcp_manager

        mcp_summary = get_mcp_manager().prompt_summary()
        if mcp_summary:
            lines.append("MCP:")
            lines.extend("  " + row for row in mcp_summary.splitlines())
    except Exception:
        pass
    lines.append(
        "На приветствия и общие вопросы без просьбы создать/изменить файл НЕ вызывай инструменты — "
        "ответь обычным текстом. В write_file запрещены заглушки, TODO и pass. "
        "Если задача требует файла — ВЫЗЫВАЙ инструмент (make_docx/make_xlsx/make_pptx/"
        "make_pdf/pdf_*/write_file), а не отвечай, что инструментов нет. "
        "Для Linux-команд просто напиши команду в ``` блоке. "
        "После создания файла проверь его через `verify_output \"<path>\"` и верни путь."
    )
    return "\n".join(lines)


def is_tools_prompt_present(text: str) -> bool:
    return _PROMPT_MARKER in (text or "")
