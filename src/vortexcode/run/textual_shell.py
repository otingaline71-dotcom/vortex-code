"""Full-screen Textual shell for VortexCode.

The existing prompt_toolkit shell remains available as a fallback and via
``VORTEX_LEGACY_TUI=1``. This screen reuses the same Vortex runtime and agent
engine, while keeping layout, navigation, and agent output inside Textual.
"""

from __future__ import annotations

import shlex
import os
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable

from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    ContentSwitcher,
    DataTable,
    Footer,
    Header,
    Input,
    RichLog,
    Select,
    Static,
    TextArea,
)

from vortexcode.agent.hooks.abstract import AbstractAgentHook
from vortexcode.security import redact_secrets

TaskRunner = Callable[[str, str], str]

_MODES = ("hybrid", "coder", "swe", "docs", "math-lean", "cybersec", "audit")

# (command, usage, description, takes_argument)
class _PromptTextArea(TextArea):
    """Prompt input: Enter sends, Shift+Enter adds a line, menu intercepts keys."""

    async def _on_key(self, event: events.Key) -> None:
        handler = getattr(self.app, "_handle_prompt_menu_key", None)
        if callable(handler) and handler(event):
            return
        key = event.key
        if key == "enter":
            sender = getattr(self.app, "action_send_prompt", None)
            if callable(sender):
                sender()
            event.stop()
            event.prevent_default()
            return
        if key in ("shift+enter", "ctrl+j") or (key == "enter" and getattr(event, "shift", False)):
            start, end = self.selection
            self._replace_via_keyboard("\n", start, end)
            event.stop()
            event.prevent_default()
            return
        await super()._on_key(event)


_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_SPINNER_COLORS = ("#89b4fa", "#b4befe", "#cba6f7", "#f5c2e7", "#89dceb", "#a6e3a1")
_WAVE_BLOCKS = "▁▂▃▄▅▆▇█"


class _ThinkingIndicator(Static):
    """Animated "thinking" strip shown in the chat while a task is running."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__("", **kwargs)
        self._timer: Any = None
        self._frame = 0
        self._stage = "Размышляю"
        self._started_at = 0.0
        self._active = False

    def start(self, stage: str = "Размышляю") -> None:
        if stage:
            self._stage = stage
        if self._active:
            return
        self._active = True
        self._frame = 0
        self._started_at = time.monotonic()
        self.add_class("active")
        if self._timer is None:
            self._timer = self.set_interval(0.09, self._tick)
        self._render_frame()

    def stop(self) -> None:
        self._active = False
        self.remove_class("active")
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        self.update(Text(""))

    def set_stage(self, stage: str) -> None:
        if not stage:
            return
        self._stage = stage
        if self._active:
            self._render_frame()

    def on_unmount(self) -> None:
        self.stop()

    def _tick(self) -> None:
        if not self._active:
            return
        self._frame += 1
        self._render_frame()

    def _render_frame(self) -> None:
        frame = self._frame
        palette = _SPINNER_COLORS
        text = Text()
        text.append("✦ ", style=f"bold {palette[(frame + 2) % len(palette)]}")
        text.append(
            _SPINNER_FRAMES[frame % len(_SPINNER_FRAMES)],
            style=f"bold {palette[frame % len(palette)]}",
        )
        text.append("  ", style="#585b70")
        text.append(self._stage, style="bold #b4befe")
        dot_count = (frame // 2) % 4
        text.append("•" * dot_count, style="#89b4fa")
        text.append(" " * (3 - dot_count))
        text.append("   ")

        width = 14
        peak = frame % width
        for index in range(width):
            distance = abs(index - peak)
            distance = min(distance, width - distance)
            level = max(0, 7 - distance)
            if level >= 6:
                color = "#f5c2e7"
            elif level >= 4:
                color = "#89b4fa"
            elif level >= 2:
                color = "#74c7ec"
            else:
                color = "#45475a"
            text.append(_WAVE_BLOCKS[level], style=color)

        elapsed = max(0.0, time.monotonic() - self._started_at)
        text.append(f"  {elapsed:4.1f}s", style="#6c7086")
        text.append("   Esc — стоп", style="#585b70")
        self.update(text)


_COMMAND_MENU: tuple[tuple[str, str, str, bool], ...] = (
    ("/new", "/new [название]", "Создать новый чат", True),
    ("/update", "/update [check]", "Проверить обновления на GitHub и обновить", False),
    ("/help", "/help", "Показать список команд", False),
    ("/status", "/status", "Статус модели, режима, MCP и купона", False),
    ("/clear", "/clear", "Очистить историю чата", False),
    ("/mode", "/mode <режим>", "Сменить режим: hybrid, coder, docs, math-lean…", True),
    ("/plan", "/plan [задача]", "Режим плана без изменения файлов", True),
    ("/build", "/build [задача]", "Режим выполнения с инструментами", True),
    ("/models", "/models", "Открыть Центр моделей", False),
    ("/model", "/model <id>", "Активировать модель по ID", True),
    ("/prize-key", "/prize-key <ключ>", "Активировать призовой ключ «Аарон АИ» + MCP", True),
    ("/mcp", "/mcp [connect]", "Статус и подключение MCP-серверов", False),
    ("/connect", "/connect", "Подключить MCP-серверы (SSH + self)", False),
    ("/debug", "/debug", "Открыть диагностику и статус", False),
    ("/attach", "/attach <путь>", "Прикрепить файл к контексту", True),
    ("/cd", "/cd <путь>", "Сменить рабочую папку", True),
    ("/agents", "/agents", "Показать субагентов и пайплайны", False),
    ("/run", "/run <задача>", "Запустить агента с задачей", True),
    ("/web", "/web", "Открыть веб-центр в браузере", False),
    ("/legacy", "/legacy", "Классическая оболочка", False),
    ("/exit", "/exit", "Выход из TUI", False),
)


class _TextualAgentHook(AbstractAgentHook):
    """Send compact, redacted agent progress into the Textual chat log."""

    def __init__(self, app: "VortexTextualApp") -> None:
        self.app = app
        self.step = 0

    def on_step_start(self) -> None:
        self.step += 1
        if self.app._cancel_requested.is_set():
            raise KeyboardInterrupt
        self.app._post_from_worker(
            self.app._set_agent_status, f"Выполняется · шаг {self.step}"
        )
        self.app._post_from_worker(
            self.app._set_thinking_stage, f"Размышляю · шаг {self.step}"
        )

    def on_actions_generated(self, *, step: Any) -> None:
        action = redact_secrets(str(getattr(step, "action", "") or "")).strip()
        if action.startswith("submit "):
            self.app._post_from_worker(self.app._set_thinking_stage, "Формирую ответ")
            return
        if not action:
            return
        self.app._post_from_worker(
            self.app._set_thinking_stage, f"Выполняю действие · шаг {self.step}"
        )
        summary = action.splitlines()[0][:220]
        self.app._post_from_worker(
            self.app._append_event,
            f"ШАГ {self.step}",
            Text(summary, style="#89b4fa"),
            "#45475a",
        )

    def on_step_done(self, *, step: Any, info: Any) -> None:
        observation = redact_secrets(
            str(getattr(step, "observation", "") or "")
        ).strip()
        if not observation or str(getattr(step, "action", "")).startswith("submit "):
            return
        self.app._post_from_worker(
            self.app._set_thinking_stage, f"Анализирую результат · шаг {self.step}"
        )
        if len(observation) > 720:
            observation = observation[:680] + "\n… вывод сокращён"
        failed = getattr(step, "exit_status", None) not in (
            None,
            "ok",
            "file_created",
            "edited",
            "submitted",
        )
        self.app._post_from_worker(
            self.app._append_event,
            "РЕЗУЛЬТАТ",
            Text(observation, style="#f38ba8" if failed else "#cdd6f4"),
            "#f38ba8" if failed else "#313244",
        )


class VortexTextualApp(App[str | None]):
    """Полноэкранное рабочее пространство VortexCode на Textual."""

    TITLE = "Аарон АИ"
    SUB_TITLE = "РАБОЧЕЕ ПРОСТРАНСТВО"
    BINDINGS = [
        Binding("ctrl+1", "show_overview", "Обзор", priority=True),
        Binding("ctrl+2", "show_chat", "Чат", priority=True),
        Binding("ctrl+3", "show_models", "Модели", priority=True),
        Binding("ctrl+4", "show_diagnostics", "Диагностика", priority=True),
        Binding("f12", "legacy_shell", "Классическая оболочка", priority=True),
        Binding("ctrl+q", "quit", "Выход", priority=True),
        Binding("ctrl+c", "quit", "Выход", show=False, priority=True),
        Binding("escape", "stop_task", "Стоп", show=False, priority=True),
        Binding("ctrl+enter", "send_prompt", "Отправить", show=False, priority=True),
    ]

    CSS = """
    Screen {
        background: #1e1e2e;
        color: #cdd6f4;
    }

    Header {
        height: 1;
        background: #181825;
        color: #b4befe;
    }

    Footer {
        height: 1;
        background: #11111b;
        color: #a6adc8;
    }

    #app-layout {
        height: 1fr;
    }

    #sidebar {
        width: 31;
        min-width: 20;
        padding: 1;
        background: #181825;
        border-right: solid #313244;
    }

    #brand {
        height: 1;
        color: #b4befe;
        text-style: bold;
        content-align: left middle;
    }

    #brand-caption {
        height: 1;
        margin-bottom: 1;
        color: #6c7086;
    }

    .nav {
        width: 1fr;
        height: 3;
        margin-bottom: 1;
        padding: 0 1;
        border: none;
        background: #181825;
        color: #cdd6f4;
        content-align: left middle;
    }

    .nav:hover {
        background: #313244;
        color: #b4befe;
    }

    .nav.active {
        background: #313244;
        color: #b4befe;
        text-style: bold;
    }

    #sidebar-status {
        height: 1fr;
        padding-top: 0;
        border-top: solid #313244;
        color: #a6adc8;
        overflow: hidden;
    }

    #pages {
        width: 1fr;
        height: 1fr;
    }

    .page {
        width: 1fr;
        height: 1fr;
        padding: 1 2;
    }

    #page-overview {
        overflow-y: auto;
    }

    #hero {
        height: auto;
        min-height: 8;
        margin-bottom: 1;
        padding: 1 2;
        border: round #45475a;
        background: #181825;
    }

    #hero-title {
        height: 2;
        color: #b4befe;
        text-style: bold;
    }

    #hero-copy {
        color: #a6adc8;
    }

    #metrics {
        height: 8;
        margin-bottom: 1;
    }

    .metric {
        width: 1fr;
        height: 7;
        margin-right: 1;
        padding: 1;
        border: round #313244;
        background: #181825;
    }

    .metric-title {
        height: 1;
        color: #6c7086;
        text-style: bold;
    }

    .metric-value {
        height: 2;
        color: #cdd6f4;
        text-style: bold;
    }

    #quick-actions {
        height: 3;
        margin-bottom: 1;
    }

    #quick-actions Button {
        margin-right: 1;
    }

    #overview-panels {
        height: 10;
    }

    .info-card {
        width: 1fr;
        height: 9;
        margin-right: 1;
        padding: 1;
        border: round #313244;
        background: #181825;
    }

    .info-body {
        color: #cdd6f4;
    }

    Button.-primary {
        background: #89b4fa;
        color: #11111b;
        text-style: bold;
    }

    #page-chat {
        height: 1fr;
    }

    #chat-topbar {
        height: 3;
        align: left middle;
    }

    #chat-title {
        width: 1fr;
        height: 2;
        color: #b4befe;
        text-style: bold;
    }

    #new-chat-button {
        width: 18;
        margin-right: 1;
    }

    #transcript {
        height: 1fr;
        padding: 1;
        border: round #313244;
        background: #181825;
    }

    #thinking-panel {
        display: none;
        height: 3;
        margin-top: 1;
        padding: 0 1;
        border: round #45475a;
        background: #181825;
        color: #b4befe;
    }

    #thinking-panel.active {
        display: block;
        border: round #89b4fa;
        background: #1e1e2e;
    }

    #composer {
        height: 6;
        margin-top: 1;
    }

    #prompt-input {
        width: 1fr;
        height: 5;
        border: round #45475a;
        background: #181825;
    }

    #send-button {
        width: 12;
        margin-left: 1;
        margin-top: 1;
    }

    #chat-hint {
        height: 1;
        margin-top: 1;
        color: #6c7086;
    }

    #command-menu {
        display: none;
        height: auto;
        max-height: 12;
        margin: 0 1 1 1;
        padding: 0 1;
        border: round #45475a;
        background: #11111b;
        color: #cdd6f4;
    }

    #command-menu.visible {
        display: block;
    }

    #page-models, #page-diagnostics {
        height: 1fr;
    }

    .model-form {
        height: auto;
        margin-bottom: 1;
        padding: 1;
        border: round #313244;
        background: #181825;
    }

    .form-title {
        height: 1;
        margin-bottom: 1;
        color: #b4befe;
        text-style: bold;
    }

    .form-row {
        height: 3;
    }

    .form-row Select {
        width: 25;
        margin-right: 1;
    }

    .form-row Input {
        width: 1fr;
        margin-right: 1;
    }

    .form-row Button {
        min-width: 18;
        margin-right: 1;
    }

    .form-note {
        height: 2;
        color: #a6adc8;
    }

    .page-title {
        height: 2;
        color: #b4befe;
        text-style: bold;
    }

    #session-table {
        height: 9;
        margin: 1 0;
        border: round #313244;
        background: #181825;
    }

    #model-table {
        height: 12;
        margin: 1 0;
        border: round #313244;
        background: #181825;
    }

    #model-actions {
        height: 3;
    }

    #model-actions Button {
        margin-right: 1;
    }

    #diagnostics-report {
        height: 1fr;
        padding: 1 2;
        border: round #313244;
        background: #181825;
    }

    Screen.compact #sidebar {
        width: 20;
        padding: 1 0;
    }

    Screen.narrow #sidebar {
        width: 15;
        padding: 0;
    }

    Screen.narrow #brand-caption {
        display: none;
    }

    Screen.narrow .nav {
        padding: 0;
        content-align: center middle;
    }

    Screen.tiny #sidebar {
        display: none;
    }
    """

    def __init__(
        self,
        runtime: Any,
        *,
        workspace_dir: Path,
        port: int = 8765,
        initial_mode: str = "hybrid",
        task_runner: TaskRunner | None = None,
        model_center: Any | None = None,
    ) -> None:
        super().__init__()
        self.runtime = runtime
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.port = int(port)
        self.harness_mode = initial_mode if initial_mode in _MODES else "hybrid"
        self._task_runner = task_runner
        self._model_center_override = model_center
        self._model_center_cache: Any | None = None
        self._selected_model_id: str | None = None
        self._busy = False
        self._operation: str | None = None
        self._pending_prompt_tokens = 0
        self._cancel_requested = threading.Event()
        self._command_items: list[tuple[str, str, str, bool]] = []
        self._command_selected = 0
        self._command_filter = ""
        self._command_menu_visible = False
        self._command_suppressed_text = ""
        self.title = "VortexCode"
        self.sub_title = "РАБОЧЕЕ ПРОСТРАНСТВО"
        self.runtime.harness_mode = self.harness_mode
        if not hasattr(self.runtime, "ui_mode"):
            self.runtime.ui_mode = "build"
        if not hasattr(self.runtime, "fail_fast"):
            self.runtime.fail_fast = False

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True, icon="◆")
        with Horizontal(id="app-layout"):
            with Vertical(id="sidebar"):
                yield Static("◆  Аарон АИ", id="brand")
                yield Static("VORTEXCODE · РАБОЧЕЕ ПРОСТРАНСТВО", id="brand-caption")
                yield Button("⌂  Обзор", id="nav-overview", classes="nav active")
                yield Button("◉  Чат", id="nav-chat", classes="nav")
                yield Button("◈  Модели", id="nav-models", classes="nav")
                yield Button("⚙  Диагностика", id="nav-diagnostics", classes="nav")
                yield Static("", id="sidebar-status")

            with ContentSwitcher(id="pages", initial="page-overview"):
                with VerticalScroll(id="page-overview", classes="page"):
                    yield Static("СЕССИИ И ФАЙЛЫ", classes="page-title")
                    yield DataTable(id="session-table", cursor_type="row")
                    with Vertical(id="hero"):
                        yield Static("Создавай. Проверяй. Запускай.", id="hero-title")
                        yield Static(
                            "Рабочее пространство разработчика с агентом VortexCode на модели «Аарон АИ».",
                            id="hero-copy",
                        )
                    with Horizontal(id="metrics"):
                        with Vertical(classes="metric"):
                            yield Static("РАБОЧАЯ ПАПКА", classes="metric-title")
                            yield Static("", id="workspace-value", classes="metric-value")
                        with Vertical(classes="metric"):
                            yield Static("АКТИВНАЯ МОДЕЛЬ", classes="metric-title")
                            yield Static("", id="model-value", classes="metric-value")
                        with Vertical(classes="metric"):
                            yield Static("СЕССИЯ", classes="metric-title")
                            yield Static("", id="session-value", classes="metric-value")
                    with Horizontal(id="quick-actions"):
                        yield Button("＋ Новый чат", id="action-chat", variant="primary")
                        yield Button("Центр моделей", id="action-models")
                        yield Button("Классическая оболочка", id="action-legacy")
                    with Horizontal(id="overview-panels"):
                        with Vertical(classes="info-card"):
                            yield Static("БЫСТРЫЙ СТАРТ", classes="metric-title")
                            yield Static(
                                "Опиши задачу в чате.\n"
                                "/plan — сначала план · /build — выполнение\n"
                                "/attach <путь> — добавить файл",
                                classes="info-body",
                            )
                        with Vertical(classes="info-card"):
                            yield Static("ПОСЛЕДНЯЯ АКТИВНОСТЬ", classes="metric-title")
                            yield Static("", id="activity-value", classes="info-body")
                    yield Static(
                        "Опиши задачу в чате · /mode меняет режим · Ctrl+1–4 переключают разделы",
                        id="overview-hint",
                    )

                with Vertical(id="page-chat", classes="page"):
                    with Horizontal(id="chat-topbar"):
                        yield Static("СЕССИЯ  /  BUILD", id="chat-title")
                        yield Button("＋ Новый чат", id="new-chat-button", variant="primary")
                    yield RichLog(
                        id="transcript",
                        auto_scroll=True,
                        wrap=True,
                        highlight=True,
                        markup=False,
                    )
                    yield _ThinkingIndicator(id="thinking-panel")
                    with Horizontal(id="composer"):
                        yield _PromptTextArea(
                            placeholder="Опиши задачу для «Аарон АИ»…",
                            id="prompt-input",
                            soft_wrap=True,
                            show_line_numbers=False,
                        )
                        yield Button("Отправить", id="send-button", variant="primary")
                    yield Static("", id="command-menu")
                    yield Static(
                        "Enter — отправить · Shift+Enter — новая строка · / — команды · Tab/Enter — выбрать · Esc — закрыть",
                        id="chat-hint",
                    )

                with VerticalScroll(id="page-models", classes="page"):
                    yield Static("ЦЕНТР МОДЕЛЕЙ", classes="page-title")
                    with Vertical(classes="model-form"):
                        yield Static("API-КЛЮЧ ПРОВАЙДЕРА", classes="form-title")
                        with Horizontal(classes="form-row"):
                            yield Select(
                                [("Загрузка провайдеров…", "")],
                                value="",
                                allow_blank=True,
                                id="cloud-provider",
                            )
                            yield Input(
                                placeholder="API-ключ (ввод скрыт)",
                                password=True,
                                id="cloud-api-key",
                            )
                        with Horizontal(classes="form-row"):
                            yield Button(
                                "Проверить и сохранить",
                                id="check-cloud-key",
                                variant="primary",
                            )
                            yield Button(
                                "Удалить ключ",
                                id="delete-cloud-key",
                                variant="error",
                            )
                        yield Static("", id="cloud-key-result", classes="form-note")
                    with Vertical(classes="model-form"):
                        yield Static("ПРИЗОВЫЕ КЛЮЧИ · ААРОН АИ", classes="form-title")
                        with Horizontal(classes="form-row"):
                            yield Input(
                                placeholder="Вставьте мой фирменный ключ со страницы выигрыша",
                                password=True,
                                id="prize-key-input",
                            )
                            yield Button(
                                "Активировать ключ",
                                id="activate-prize-key",
                                variant="primary",
                            )
                        yield Static(
                            "Принимаются только ключи со страницы выигрыша: активируют «Аарон АИ» и MCP.",
                            classes="form-note",
                        )
                        yield Static("", id="prize-key-result", classes="form-note")
                    yield Static(
                        "РЕЕСТР МОДЕЛЕЙ · выбери строку, затем нажми «Активировать модель»",
                        classes="form-title",
                    )
                    yield DataTable(id="model-table", cursor_type="row")
                    with Horizontal(id="model-actions"):
                        yield Button(
                            "Активировать модель",
                            id="activate-model",
                            variant="primary",
                        )
                        yield Select(
                            [
                                ("Низкий", "low"),
                                ("Средний", "medium"),
                                ("Высокий", "high"),
                                ("Выключен", "off"),
                            ],
                            value="medium",
                            allow_blank=False,
                            id="reasoning-level",
                        )
                        yield Button(
                            "Сохранить уровень для модели",
                            id="save-reasoning",
                        )
                        yield Button("Открыть веб-центр", id="open-model-center")

                with VerticalScroll(id="page-diagnostics", classes="page"):
                    yield Static("СОСТОЯНИЕ СИСТЕМЫ", classes="page-title")
                    yield Static("", id="diagnostics-report")

        yield Footer()

    def on_mount(self) -> None:
        self._refresh_overview()
        self._refresh_models()
        self._refresh_cloud_provider_select()
        self._refresh_diagnostics()
        self._hide_command_menu()
        self._write_panel(
            "VortexCode",
            Text(
                "Рабочая среда готова. Начни задачу в чате или нажми F12 для классической оболочки.",
                style="#cdd6f4",
            ),
            "#45475a",
        )
        self._load_recent_history()
        self._schedule_update_check()
        self._schedule_mcp_warmup()

    def _schedule_mcp_warmup(self) -> None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        thread = threading.Thread(
            target=self._mcp_warmup_worker,
            name="vortex-mcp-sidebar-warmup",
            daemon=True,
        )
        thread.start()

    def _mcp_warmup_worker(self) -> None:
        try:
            from vortexcode.mcp import get_mcp_manager

            get_mcp_manager().activate_configured()
            self._post_from_worker(self._refresh_sidebar_info)
        except Exception:
            pass

    def _schedule_update_check(self) -> None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        if (os.environ.get("VORTEX_UPDATE_CHECK") or "").strip().lower() in ("0", "false", "off", "no"):
            return
        thread = threading.Thread(target=self._update_check_worker, name="vortex-update-check", daemon=True)
        thread.start()

    def _update_check_worker(self) -> None:
        try:
            from vortexcode.tools.self_update import check_for_updates

            report = check_for_updates()
            if report.update_available:
                self._post_from_worker(
                    self._notify_update_available,
                    int(report.behind or 0),
                    report.remote_commit[:10],
                    report.latest_subject,
                )
        except Exception:
            pass

    def _notify_update_available(self, behind: int, commit: str, subject: str) -> None:
        message = f"На GitHub найдено обновление: {behind} коммит(ов)"
        if commit:
            message += f" · {commit}"
        if subject:
            message += f" · {subject}"
        self._write_panel(
            "ОБНОВЛЕНИЕ ДОСТУПНО",
            Text(f"{message}\nВведите /update, чтобы проверить и установить обновление.", style="#f9e2af"),
            "#f9e2af",
        )
        self.notify(f"Найдено обновление ({behind}). Введите /update.", severity="information")

    # ------------------------------------------------------- slash-команды (меню)
    def _hide_command_menu(self) -> None:
        self._command_menu_visible = False
        try:
            menu = self.query_one("#command-menu", Static)
            menu.remove_class("visible")
            menu.update(Text(""))
        except Exception:
            pass

    def _render_command_menu(self) -> None:
        try:
            menu = self.query_one("#command-menu", Static)
        except Exception:
            return
        items = self._command_items
        if not items or not self._command_menu_visible:
            self._hide_command_menu()
            return
        window = 9
        start = 0
        if len(items) > window:
            start = max(0, min(self._command_selected - window // 2, len(items) - window))
        visible = items[start : start + window]
        text = Text()
        for offset, item in enumerate(visible):
            index = start + offset
            _name, usage, description, _takes_arg = item
            selected = index == self._command_selected
            if selected:
                style = "bold #1e1e2e on #89b4fa"
                text.append(f"▶ {usage:<25} {description}", style=style)
                text.append("\n", style=style)
            else:
                text.append(f"  {usage:<25} ", style="#a6e3a1")
                text.append(f"{description}\n", style="#cdd6f4")
        if len(items) > window:
            text.append(f"  ↑↓ выбор ({self._command_selected + 1}/{len(items)}) · Tab/Enter — вставить", style="#6c7086")
        menu.add_class("visible")
        menu.update(text)

    def _update_command_menu(self) -> None:
        try:
            area = self.query_one("#prompt-input", TextArea)
        except Exception:
            return
        text = (area.text or "").lstrip()
        if self._command_suppressed_text and text == self._command_suppressed_text:
            self._hide_command_menu()
            return
        self._command_suppressed_text = ""
        if (
            not text.startswith("/")
            or "\n" in text
            or len(text.split()) > 1
            or text.endswith((" ", "\t"))
        ):
            self._hide_command_menu()
            self._command_filter = ""
            return
        prefix = text.split(None, 1)[0].lower()
        items = [item for item in _COMMAND_MENU if item[0].lower().startswith(prefix)]
        if not items:
            self._hide_command_menu()
            self._command_filter = ""
            return
        if prefix != self._command_filter:
            self._command_selected = 0
            self._command_filter = prefix
        self._command_items = items
        if self._command_selected >= len(items):
            self._command_selected = 0
        self._command_menu_visible = True
        self._render_command_menu()

    def _apply_selected_command(self, *, execute: bool = False) -> None:
        if not self._command_items:
            return
        name, _usage, _description, takes_arg = self._command_items[self._command_selected]
        try:
            area = self.query_one("#prompt-input", TextArea)
        except Exception:
            return
        if execute and not takes_arg:
            area.text = ""
            self._hide_command_menu()
            self._submit_prompt(name)
            return
        insert = name + (" " if takes_arg else "")
        self._command_suppressed_text = insert.lstrip()
        area.text = insert
        try:
            area.move_cursor((0, len(insert)))
        except Exception:
            pass
        self._hide_command_menu()
        area.focus()

    @on(TextArea.Changed, "#prompt-input")
    def _on_prompt_text_changed(self, event: TextArea.Changed) -> None:
        self._update_command_menu()

    def _handle_prompt_menu_key(self, event: events.Key) -> bool:
        if not self._command_menu_visible:
            return False
        key = event.key
        if key in ("down", "up"):
            if self._command_items:
                step = 1 if key == "down" else -1
                self._command_selected = (self._command_selected + step) % len(self._command_items)
                self._render_command_menu()
            event.stop()
            event.prevent_default()
            return True
        if key == "tab":
            self._apply_selected_command(execute=False)
            event.stop()
            event.prevent_default()
            return True
        if key == "enter":
            self._apply_selected_command(execute=True)
            event.stop()
            event.prevent_default()
            return True
        if key == "escape":
            self._hide_command_menu()
            event.stop()
            event.prevent_default()
            return True
        return False

    def on_resize(self, event: Any) -> None:
        width = int(event.size.width)
        self.screen.set_class(width < 94, "compact")
        self.screen.set_class(width < 78, "narrow")
        self.screen.set_class(width < 62, "tiny")

    def _load_recent_history(self) -> None:
        try:
            turns = self.runtime.env.memory.get_summary_stats().get("recent_turns") or []
        except Exception:
            return
        log = self.query_one("#transcript", RichLog)
        for turn in turns[-4:]:
            user_text = redact_secrets(str(turn.get("user") or "")).strip()
            assistant_text = redact_secrets(
                str(turn.get("ai") or turn.get("assistant_summary") or "")
            ).strip()
            if user_text:
                log.write(
                    Panel(
                        Text(user_text[:1200], style="#cdd6f4"),
                        title="ВЫ",
                        border_style="#89b4fa",
                        padding=(0, 1),
                    )
                )
            if assistant_text:
                log.write(
                    Panel(
                        Markdown(assistant_text[:1800]),
                        title="VORTEXCODE",
                        border_style="#a6e3a1",
                        padding=(0, 1),
                    )
                )

    def _center(self) -> Any | None:
        if self._model_center_override is not None:
            return self._model_center_override
        if self._model_center_cache is None:
            try:
                from vortexcode.model_center import get_center

                self._model_center_cache = get_center()
            except Exception:
                return None
        return self._model_center_cache

    def _active_model_label(self) -> str:
        center = self._center()
        if center is not None:
            try:
                active = center.registry.get_active()
                if active is not None:
                    return f"{active.name} · {active.source}"
            except Exception:
                pass
        try:
            from vortexcode.bridge.free_llm_router import get_free_router

            return get_free_router().get_active_summary()
        except Exception:
            return "Бесплатный пул моделей · авто"

    @staticmethod
    def _estimate_text_tokens(text: str) -> int:
        if not text:
            return 0
        non_ascii = sum(1 for char in text if ord(char) > 127)
        ascii_count = len(text) - non_ascii
        return int(ascii_count / 3.5 + non_ascii / 1.6) + 1

    def _context_window_limit(self) -> int:
        center = self._center()
        if center is not None:
            try:
                active = center.registry.get_active()
                if active is not None:
                    limit = int(getattr(active, "context_window", 0) or 0)
                    if not limit:
                        cfg = getattr(active, "config", None)
                        if isinstance(cfg, dict):
                            limit = int(cfg.get("context_window") or 0)
                    if limit > 0:
                        return limit
            except Exception:
                pass
        try:
            from vortexcode.bridge.free_llm_router import get_free_router

            router = get_free_router()
            rows = router.list_nodes_status()
            selected = next((row for row in rows if row.get("selected")), None)
            if selected and int(selected.get("context_window") or 0) > 0:
                return int(selected["context_window"])
            preferred = str(router.get_preferred_model() or "auto")
            if preferred != "auto":
                match = next(
                    (
                        row
                        for row in rows
                        if row.get("id") == preferred or row.get("model") == preferred
                    ),
                    None,
                )
                if match and int(match.get("context_window") or 0) > 0:
                    return int(match["context_window"])
            active_windows = [
                int(row.get("context_window") or 0)
                for row in rows
                if row.get("status") == "active" and int(row.get("context_window") or 0) > 0
            ]
            if active_windows:
                return max(active_windows)
        except Exception:
            pass
        return 131072

    def _estimate_context_tokens(self, env: Any, stats: dict[str, Any]) -> int:
        tokens = 1200  # base system/tool prompt approximation
        memory = getattr(env, "memory", None) if env is not None else None
        workspace = getattr(env, "workspace_dir", self.workspace_dir) if env is not None else self.workspace_dir
        try:
            turns = getattr(memory, "conversation_turns", None) if memory is not None else None
            if not turns:
                turns = stats.get("recent_turns") or []
            for turn in list(turns or [])[-16:]:
                if isinstance(turn, dict):
                    tokens += self._estimate_text_tokens(str(turn.get("user") or ""))
                    tokens += self._estimate_text_tokens(str(turn.get("ai") or turn.get("assistant_summary") or ""))
            facts = getattr(memory, "facts", None) if memory is not None else None
            for fact in list(facts or [])[-10:]:
                tokens += self._estimate_text_tokens(str(fact)[:500])
            pinned = list((stats.get("pinned_files") or getattr(memory, "pinned_files", []) or [])[-2:])
            for rel in pinned:
                path = Path(str(rel)).expanduser()
                if not path.is_absolute():
                    path = Path(workspace) / path
                if not path.is_file() or path.stat().st_size > 2_000_000:
                    continue
                if path.suffix.lower() in {
                    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".pdf",
                    ".zip", ".tar", ".gz", ".exe", ".dll", ".so", ".bin",
                }:
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")[:900]
                    tokens += self._estimate_text_tokens(text)
                except Exception:
                    pass
            attachments = getattr(env, "attachments", None) if env is not None else None
            for record in list(getattr(attachments, "records", []) or []):
                kind = str(getattr(record, "kind", "") or "")
                if kind == "image":
                    tokens += 800
                else:
                    tokens += self._estimate_text_tokens(str(getattr(record, "preview", "") or "")[:1200])
        except Exception:
            pass
        tokens += int(getattr(self, "_pending_prompt_tokens", 0) or 0)
        return max(0, tokens)

    def _refresh_sidebar_info(self) -> None:
        try:
            widget = self.query_one("#sidebar-status", Static)
        except Exception:
            return
        env = getattr(self.runtime, "env", None)
        stats: dict[str, Any] = {}
        try:
            if env is not None and hasattr(env, "memory"):
                stats = env.memory.get_summary_stats() or {}
        except Exception:
            stats = {}

        title = str(stats.get("chat_title") or stats.get("title") or "Основной чат").strip() or "Основной чат"
        if len(title) > 27:
            title = title[:26].rstrip() + "…"

        tokens = self._estimate_context_tokens(env, stats)
        limit = max(1, self._context_window_limit())
        raw_percent = tokens * 100 / limit
        percent = max(0, min(100, int(round(raw_percent))))
        if tokens > 0 and raw_percent < 1:
            percent_label = "<1%"
        else:
            percent_label = f"{percent}%"
        if percent >= 85:
            accent = "#f38ba8"
        elif percent >= 65:
            accent = "#f9e2af"
        else:
            accent = "#a6e3a1"
        filled = max(0, min(10, int(round(percent / 10))))
        bar = "█" * filled + "░" * (10 - filled)

        text = Text()
        text.append(title + "\n", style="bold #cdd6f4")
        text.append("\n")
        text.append("Context\n", style="bold #b4befe")
        text.append(f"{tokens:,} tokens\n", style="#cdd6f4")
        text.append(f"{percent_label} used  ", style="#a6adc8")
        text.append(bar + "\n", style=accent)
        text.append("\n")
        text.append("MCP\n", style="bold #b4befe")

        servers: list[dict[str, Any]] = []
        try:
            from vortexcode.mcp import get_mcp_manager

            mcp_status = get_mcp_manager().status()
            servers = list(mcp_status.get("servers") or [])
        except Exception:
            servers = []
        if servers:
            for srv in servers[:2]:
                name = str(srv.get("name") or "mcp")
                if len(name) > 15:
                    name = name[:14] + "…"
                connected = bool(srv.get("connected"))
                enabled = bool(srv.get("enabled", True))
                if connected:
                    dot, dot_color, label, label_color = "●", "#a6e3a1", "Connected", "#a6adc8"
                elif not enabled:
                    dot, dot_color, label, label_color = "○", "#6c7086", "Disabled", "#6c7086"
                elif srv.get("error"):
                    dot, dot_color, label, label_color = "●", "#f38ba8", "Error", "#f38ba8"
                else:
                    dot, dot_color, label, label_color = "○", "#f9e2af", "Offline", "#6c7086"
                text.append(f"{dot} ", style=f"bold {dot_color}")
                text.append(name.ljust(15)[:15], style="#cdd6f4")
                text.append(f"  {label}\n", style=label_color)
        else:
            text.append("○ не настроено\n", style="#6c7086")
        text.append("\n")
        text.append(f"{self.harness_mode.upper()} · {self.port}\n", style="#a6adc8")
        text.append(
            "ПЕСОЧНИЦА ОК" if getattr(env, "last_sandbox_passed", True) else "ОШИБКА ПЕСОЧНИЦЫ",
            style="#a6adc8",
        )
        widget.update(text)

    def _refresh_overview(self) -> None:
        self._refresh_sessions()
        env = getattr(self.runtime, "env", None)
        workspace = getattr(env, "workspace_dir", self.workspace_dir)
        try:
            workspace_text = str(Path(workspace).expanduser())
        except (OSError, TypeError, ValueError):
            workspace_text = str(workspace)
        self.query_one("#workspace-value", Static).update(
            Text(workspace_text, style="#89b4fa")
        )
        self.query_one("#model-value", Static).update(
            Text(self._active_model_label(), style="#a6e3a1")
        )
        try:
            stats = env.memory.get_summary_stats()
            session = (
                f"Чат #{stats.get('chat_num', 1)} · "
                f"{stats.get('turns', 0)} ходов · "
                f"{len(stats.get('pinned_files') or [])} файлов"
            )
            recent = stats.get("recent_turns") or []
            activity_lines = [
                "• " + redact_secrets(" ".join(str(item.get("user") or "").split()))[:58]
                for item in recent[-2:]
                if str(item.get("user") or "").strip()
            ]
            activity = "\n".join(activity_lines) or "История пока пустая"
        except Exception:
            session = "Готово"
            activity = "История недоступна"
        self.query_one("#session-value", Static).update(
            Text(session, style="#f9e2af")
        )
        self.query_one("#activity-value", Static).update(
            Text(activity, style="#a6adc8")
        )
        self._refresh_sidebar_info()

    def _refresh_sessions(self) -> None:
        table = self.query_one("#session-table", DataTable)
        table.clear(columns=True)
        table.add_columns(
            "#",
            "ЧАТ",
            "СТАТУС",
            "ОБНОВЛЁН",
            "СООБЩ.",
            "ФАЙЛЫ",
            "ПОСЛЕДНЕЕ СООБЩЕНИЕ",
        )
        try:
            chats = list(self.runtime.env.memory.list_chats())
        except Exception:
            chats = []
        for chat in chats[:200]:
            num = int(chat.get("num", 0) or 0)
            status = "активная" if chat.get("active") else ("первый" if num == 1 else "")
            table.add_row(
                str(num),
                str(chat.get("title", "")),
                status,
                str(chat.get("updated_at", "")),
                str(chat.get("turns", 0)),
                str(chat.get("files", 0)),
                str(chat.get("last_preview", "")),
                key=str(chat.get("id", "")),
            )

    @on(DataTable.RowSelected, "#session-table")
    def _on_session_row_selected(self, event: DataTable.RowSelected) -> None:
        chat_id = str(event.row_key.value or "")
        if not chat_id:
            return
        try:
            stats = self.runtime.env.memory.switch_chat(chat_id)
        except Exception as exc:
            self.notify(redact_secrets(str(exc)), severity="error")
            return
        title = str(stats.get("chat_title") or chat_id)
        self.notify(f"Активный чат: #{stats.get('chat_num', '?')} · {title}", severity="information")
        self._refresh_overview()

    def _refresh_models(self) -> None:
        table = self.query_one("#model-table", DataTable)
        table.clear(columns=True)
        table.add_columns("АКТИВНАЯ", "МОДЕЛЬ", "ИСТОЧНИК", "СТАТУС", "РАССУЖДЕНИЯ")
        center = self._center()
        if center is None:
            table.add_row(
                "—", "Центр моделей недоступен", "—", "офлайн", "medium",
                key="unavailable",
            )
            return
        try:
            models = center.registry.list()
            active_id = str(center.registry.active_model_id or "")
        except Exception:
            models, active_id = [], ""

        free_nodes: list[dict[str, Any]] = []
        preferred_pool_model = "auto"
        try:
            from vortexcode.bridge.free_llm_router import get_free_router

            router = get_free_router()
            preferred_pool_model = router.get_preferred_model() or "auto"
            free_nodes = router.list_nodes_status()
        except Exception:
            pass

        row_ids: set[str] = set()
        row_order: list[str] = []
        for model in models:
            model_id = str(getattr(model, "id", ""))
            row_ids.add(model_id)
            row_order.append(model_id)
            status = str(getattr(model, "status", ""))
            status = {
                "ready": "готова",
                "running": "работает",
                "stopped": "остановлена",
                "error": "ошибка",
                "unavailable": "недоступна",
                "disabled": "отключена",
                "installed": "установлена",
            }.get(status.lower(), status)
            table.add_row(
                "●"
                if model_id == active_id
                and not (getattr(model, "source", "") == "free-router" and preferred_pool_model != "auto")
                else "",
                str(getattr(model, "name", model_id)),
                str(getattr(model, "source", "")),
                status,
                center.model_reasoning_level(model_id, model=model),
                key=model_id or None,
            )
        for node in free_nodes[:200]:
            node_id = str(node.get("id") or "")
            if not node_id:
                continue
            row_id = f"pool:{node_id}"
            if row_id in row_ids:
                continue
            row_ids.add(row_id)
            row_order.append(row_id)
            status = str(node.get("unified_status") or node.get("status") or "unknown")
            status = {
                "active": "готова",
                "needs_key": "нужен ключ",
                "rate_limited": "лимит",
                "cooldown": "пауза",
                "checking": "проверка",
                "error": "ошибка",
                "unknown": "не проверена",
            }.get(status, status)
            table.add_row(
                "●" if node_id == preferred_pool_model and preferred_pool_model != "auto" else "",
                str(node.get("model") or node_id),
                str(node.get("provider") or "Free Pool"),
                status,
                center.model_reasoning_level(row_id),
                key=row_id,
            )
        if not row_ids:
            row_ids.add("free-router:auto")
            row_order.append("free-router:auto")
            table.add_row(
                "●", "Бесплатный пул (авто)", "free-router", "готова",
                center.model_reasoning_level("free-router:auto"),
                key="free-router:auto",
            )

        if self._selected_model_id not in row_ids:
            if active_id in row_ids:
                self._selected_model_id = active_id
            elif preferred_pool_model != "auto" and f"pool:{preferred_pool_model}" in row_ids:
                self._selected_model_id = f"pool:{preferred_pool_model}"
            else:
                self._selected_model_id = row_order[0]
        self._set_reasoning_select(
            center.model_reasoning_level(self._selected_model_id)
        )
        self._refresh_prize_status()

    def _refresh_cloud_provider_select(self) -> None:
        select = self.query_one("#cloud-provider", Select)
        center = self._center()
        options: list[tuple[str, str]] = []
        if center is not None:
            try:
                for provider in center.cloud_providers():
                    name = str(provider.get("provider") or "").strip()
                    if not name:
                        continue
                    key_status = "ключ сохранён" if provider.get("has_key") else "нужен ключ"
                    options.append(
                        (
                            f"{name} · {key_status} · {provider.get('models_count', 0)} моделей",
                            name,
                        )
                    )
            except Exception:
                options = []
        if not options:
            options = [("Провайдеры недоступны", "")]
        select.set_options(options)
        if options[0][1]:
            select.value = options[0][1]

    def _save_cloud_key_from_form(self) -> None:
        if self._busy:
            self.notify("Дождись завершения текущей операции.", severity="warning")
            return
        selected = self.query_one("#cloud-provider", Select).value
        provider = selected if isinstance(selected, str) else ""
        key_input = self.query_one("#cloud-api-key", Input)
        key = key_input.value.strip()
        if not provider or not key:
            self.query_one("#cloud-key-result", Static).update(
                Text("Выбери провайдера и введи API-ключ.", style="#f9e2af")
            )
            return
        key_input.value = ""
        self._start_cloud_key_check(provider, key)

    def _start_cloud_key_check(self, provider: str, api_key: str) -> None:
        if self._busy:
            self.notify("Дождись завершения текущей операции.", severity="warning")
            return
        self._set_busy(True)
        self._set_thinking_stage("Проверяю API-ключ")
        self.query_one("#cloud-key-result", Static).update(
            Text(f"Проверяю ключ {provider} и получаю модели…", style="#89b4fa")
        )
        self._save_cloud_api_key(provider, api_key)

    def _delete_cloud_key_from_form(self) -> None:
        if self._busy:
            self.notify("Дождись завершения текущей операции.", severity="warning")
            return
        selected = self.query_one("#cloud-provider", Select).value
        provider = selected if isinstance(selected, str) else ""
        if not provider:
            self.notify("Выбери провайдера.", severity="warning")
            return
        self._set_busy(True)
        self._set_thinking_stage("Удаляю API-ключ")
        self.query_one("#cloud-key-result", Static).update(
            Text(f"Удаляю ключ {provider}…", style="#f9e2af")
        )
        self._delete_cloud_api_key(provider)

    @work(thread=True, exclusive=True, group="api-key-check")
    def _delete_cloud_api_key(self, provider: str) -> None:
        try:
            center = self._center()
            if center is None:
                raise RuntimeError("Центр моделей недоступен.")
            removed = center.delete_cloud_key(provider)
            try:
                from vortexcode.bridge.free_llm_router import get_free_router

                get_free_router().set_api_key(provider, "clear")
            except Exception:
                pass
            message = (
                f"Ключ {provider} удалён."
                if removed.get("ok")
                else f"Для {provider} сохранённого ключа не было."
            )
            self._post_from_worker(self._cloud_key_finished, message, [], False)
        except Exception as exc:
            self._post_from_worker(
                self._cloud_key_finished,
                f"Не удалось удалить ключ: {redact_secrets(str(exc))}",
                [],
                True,
            )
        finally:
            self._post_from_worker(self._set_busy, False)

    @work(thread=True, exclusive=True, group="api-key-check")
    def _save_cloud_api_key(self, provider: str, api_key: str) -> None:
        try:
            center = self._center()
            if center is None:
                raise RuntimeError("Центр моделей недоступен.")
            result = center.save_cloud_key(provider, api_key)
            if not result.get("ok"):
                check = result.get("check") or {}
                status = check.get("status")
                if check.get("scope") == "key" or status in (401, 403):
                    raise ValueError(f"{provider}: ключ отклонён провайдером.")
                if status:
                    raise ValueError(f"{provider}: проверка вернула HTTP {status}.")
                raise ValueError(f"{provider}: ключ не прошёл проверку.")
            refresh_note = ""
            try:
                refresh = center.refresh_cloud_catalog()
                refresh_note = f" Каталог обновлён, добавлено моделей: {refresh.get('added', 0)}."
            except Exception:
                refresh_note = " Ключ сохранён; каталог не обновился, проверь соединение."
            try:
                provider_rows = center.cloud_providers()
            except Exception:
                provider_rows = []
            provider_row = next(
                (
                    item
                    for item in provider_rows
                    if str(item.get("provider", "")).lower() == provider.lower()
                ),
                {},
            )
            found = [
                str(item.get("model") or item.get("id") or "")
                for item in provider_row.get("models", [])
                if item.get("model") or item.get("id")
            ]
            self._post_from_worker(
                self._cloud_key_finished,
                f"Ключ {provider} проверен и сохранён.{refresh_note}",
                found,
                False,
            )
        except Exception as exc:
            self._post_from_worker(
                self._cloud_key_finished,
                f"Не удалось сохранить ключ: {redact_secrets(str(exc))}",
                [],
                True,
            )
        finally:
            self._post_from_worker(self._set_busy, False)

    def _cloud_key_finished(
        self,
        message: str,
        models: list[str],
        failed: bool,
    ) -> None:
        style = "#f38ba8" if failed else "#a6e3a1"
        detail = ", ".join(models[:8]) if models else "модели появятся в реестре после обновления"
        self.query_one("#cloud-key-result", Static).update(
            Text(f"{message}\n{detail}", style=style)
        )
        if not failed:
            self._refresh_cloud_provider_select()
            self._refresh_models()
            self._refresh_overview()

    def _refresh_prize_status(self) -> None:
        try:
            widget = self.query_one("#prize-key-result", Static)
        except Exception:
            return
        center = self._center()
        if center is None or not hasattr(center, "aaron_state"):
            widget.update(Text("", style="#cdd6f4"))
            return
        try:
            state = center.aaron_state()
        except Exception:
            widget.update(Text("", style="#cdd6f4"))
            return
        mcp = state.get("mcp") or {}
        lines = [
            f"Аарон АИ: {'активна' if state.get('active') else 'не активна'} · "
            f"ключ: {'сохранён' if state.get('key_present') else 'не активирован'}",
            f"MCP: подключено серверов {mcp.get('connected', 0)} из {mcp.get('configured', 0)}, "
            f"инструментов {len(mcp.get('tools') or [])}",
        ]
        if state.get("coupon_url"):
            lines.append(f"Страница купона: {state['coupon_url']}")
        widget.update(Text("\n".join(lines), style="#a6e3a1" if state.get("active") else "#cdd6f4"))

    def _activate_prize_key_from_form(self) -> None:
        if self._busy:
            self.notify("Дождись завершения текущей операции.", severity="warning")
            return
        key_input = self.query_one("#prize-key-input", Input)
        key = key_input.value.strip()
        if not key:
            self.query_one("#prize-key-result", Static).update(
                Text("Вставьте призовой ключ со страницы выигрыша.", style="#f9e2af")
            )
            return
        key_input.value = ""
        self._start_prize_key_activation(key)

    def _start_prize_key_activation(self, key: str) -> None:
        if self._busy:
            self.notify("Дождись завершения текущей операции.", severity="warning")
            return
        self._set_busy(True)
        self._set_thinking_stage("Активирую призовой ключ")
        self.query_one("#prize-key-result", Static).update(
            Text("Проверяю призовой ключ и активирую «Аарон АИ» с MCP…", style="#89b4fa")
        )
        self._activate_prize_key(key)

    @work(thread=True, exclusive=True, group="prize-key")
    def _activate_prize_key(self, key: str) -> None:
        try:
            center = self._center()
            if center is None:
                raise RuntimeError("Центр моделей недоступен.")
            activate = getattr(center, "activate_prize_key", None)
            if activate is None:
                raise RuntimeError("Активация призовых ключей недоступна в этом центре моделей.")
            result = activate(key)
            mcp = result.get("mcp") or {}
            message = (
                "Ключ принят: «Аарон АИ» активирована. "
                f"MCP: серверов {mcp.get('connected', 0)}, инструментов {len(mcp.get('tools') or [])}."
            )
            self._post_from_worker(self._prize_key_finished, message, False)
        except Exception as exc:
            self._post_from_worker(
                self._prize_key_finished,
                f"Ключ не активирован: {redact_secrets(str(exc))}",
                True,
            )
        finally:
            self._post_from_worker(self._set_busy, False)

    def _prize_key_finished(self, message: str, failed: bool) -> None:
        self.query_one("#prize-key-result", Static).update(
            Text(message, style="#f38ba8" if failed else "#a6e3a1")
        )
        if not failed:
            self._refresh_models()
            self._refresh_overview()
        else:
            self.notify(message, severity="error")

    def _set_reasoning_select(self, level: str) -> None:
        try:
            select = self.query_one("#reasoning-level", Select)
            select.value = level if level in {"off", "low", "medium", "high"} else "medium"
        except Exception:
            pass

    def _save_reasoning_for_selected(self) -> None:
        if not self._selected_model_id:
            self.notify("Сначала выбери модель.", severity="warning")
            return
        center = self._center()
        if center is None:
            self.notify("Центр моделей недоступен.", severity="error")
            return
        level = str(self.query_one("#reasoning-level", Select).value or "medium")
        try:
            center.set_model_reasoning_level(self._selected_model_id, level)
            self.notify(
                f"Уровень {level} сохранён для выбранной модели.",
                severity="information",
            )
            self._refresh_models()
        except Exception as exc:
            self.notify(redact_secrets(str(exc)), severity="error")

    def _refresh_diagnostics(self) -> None:
        env = getattr(self.runtime, "env", None)
        memory = "недоступно"
        try:
            stats = env.memory.get_summary_stats()
            memory = f"Чат #{stats.get('chat_num', 1)} · {stats.get('turns', 0)} ходов"
        except Exception:
            memory = "недоступно"
        plugins = "недоступно"
        try:
            enabled = [
                item for item in env.plugin_manager.list_plugins()
                if item.get("enabled")
            ]
            plugins = f"{len(enabled)} включено"
        except Exception:
            pass
        report = Text()
        report.append("Рабочая папка  ", style="bold #b4befe")
        report.append(str(getattr(env, "workspace_dir", self.workspace_dir)) + "\n")
        report.append("Клиент-порт   ", style="bold #b4befe")
        report.append(f"http://127.0.0.1:{self.port}\n")
        report.append("Режим         ", style="bold #b4befe")
        report.append(f"{self.harness_mode.upper()} / {str(getattr(self.runtime, 'ui_mode', 'build')).upper()}\n")
        report.append("Модель        ", style="bold #b4befe")
        report.append(self._active_model_label() + "\n")
        report.append("Песочница     ", style="bold #b4befe")
        report.append(
            "ОК\n" if getattr(env, "last_sandbox_passed", True) else "ОШИБКА\n",
            style="#a6e3a1" if getattr(env, "last_sandbox_passed", True) else "#f38ba8",
        )
        report.append("Плагины       ", style="bold #b4befe")
        report.append(plugins + "\n")
        report.append("Память        ", style="bold #b4befe")
        report.append(memory)
        self.query_one("#diagnostics-report", Static).update(report)

    def _show_page(self, name: str) -> None:
        if name != "chat":
            self._hide_command_menu()
        page_id = f"page-{name}"
        self.query_one("#pages", ContentSwitcher).current = page_id
        nav_ids = {
            "overview": "nav-overview",
            "chat": "nav-chat",
            "models": "nav-models",
            "diagnostics": "nav-diagnostics",
        }
        for page, button_id in nav_ids.items():
            self.query_one(f"#{button_id}", Button).set_class(page == name, "active")
        if name == "models":
            self._refresh_models()
        elif name == "diagnostics":
            self._refresh_diagnostics()
        elif name == "chat":
            self.query_one("#prompt-input", TextArea).focus()

    def _start_self_update(self, check_only: bool = False) -> None:
        if self._busy:
            self.notify("Дождись завершения текущей операции.", severity="warning")
            return
        self._operation = "update"
        self._set_busy(True)
        self._set_thinking_stage("Проверяю обновления" if check_only else "Обновляю VortexCode")
        self._write_panel(
            "ПРОВЕРКА ОБНОВЛЕНИЙ" if check_only else "ОБНОВЛЕНИЕ",
            Text("Проверяю репозиторий на GitHub…", style="#89b4fa"),
            "#89b4fa",
        )
        self._run_self_update(check_only)

    @work(thread=True, exclusive=True, group="self-update")
    def _run_self_update(self, check_only: bool) -> None:
        try:
            from vortexcode.tools.self_update import format_update_report, run_self_update

            env = getattr(self.runtime, "env", None)
            report = run_self_update(env, check_only=check_only)
            self._post_from_worker(
                self._self_update_finished,
                format_update_report(report),
                report.ok,
                int(report.behind or 0),
                check_only,
            )
        except Exception as exc:
            self._post_from_worker(
                self._self_update_finished,
                f"Ошибка обновления: {redact_secrets(str(exc))}",
                False,
                0,
                check_only,
            )
        finally:
            self._post_from_worker(self._set_busy, False)

    def _self_update_finished(
        self,
        text: str,
        ok: bool,
        behind: int,
        check_only: bool,
    ) -> None:
        if not ok:
            self._write_panel(
                "ОШИБКА ОБНОВЛЕНИЯ",
                Text(text, style="#f38ba8"),
                "#f38ba8",
            )
            self.notify("Не удалось проверить или обновить репозиторий.", severity="error")
            return
        if behind > 0 and check_only:
            title = "НАЙДЕНО ОБНОВЛЕНИЕ"
            border = "#f9e2af"
            note = f"Найдено обновлений: {behind} коммит(ов). Введите /update для установки."
        elif behind > 0 and not check_only:
            title = "ОБНОВЛЕНИЕ УСТАНОВЛЕНО"
            border = "#a6e3a1"
            note = f"Установлено обновлений: {behind}. Перезапустите TUI (Ctrl+Q → vortex)."
        else:
            title = "ОБНОВЛЕНИЕ"
            border = "#a6e3a1"
            note = "Обновлений нет — установлена актуальная версия."
        content = Text(text, style="#cdd6f4")
        if behind > 0 and not check_only:
            content.append(
                "\n\nПерезапустите TUI (Ctrl+Q → vortex), чтобы загрузить новый код.",
                style="#f9e2af",
            )
        self._write_panel(title, content, border)
        self.notify(note, severity="information")

    def _start_new_chat(self, title: str = "") -> None:
        if self._busy:
            self.notify("Дождись завершения текущей задачи.", severity="warning")
            return
        env = getattr(self.runtime, "env", None)
        memory = getattr(env, "memory", None)
        if memory is None or not hasattr(memory, "create_chat"):
            self.notify("Память чатов недоступна.", severity="error")
            return
        try:
            info = memory.create_chat(title=title or None)
        except Exception as exc:
            self.notify(f"Не удалось создать чат: {redact_secrets(str(exc))}", severity="error")
            return
        self._hide_command_menu()
        self._show_page("chat")
        transcript = self.query_one("#transcript", RichLog)
        transcript.clear()
        chat_title = str(info.get("chat_title") or title or "Новый чат")
        chat_num = info.get("chat_num")
        label = f"Чат #{chat_num} · {chat_title}" if chat_num else chat_title
        self._write_panel(
            "НОВЫЙ ЧАТ",
            Text(f"Создан новый чат: {label}\nНапиши задачу в поле ниже.", style="#a6e3a1"),
            "#89b4fa",
        )
        self._refresh_sessions()
        self._refresh_overview()
        self.notify(f"Новый чат: {label}", severity="information")

    def action_show_overview(self) -> None:
        self._show_page("overview")

    def action_show_chat(self) -> None:
        self._show_page("chat")

    def action_show_models(self) -> None:
        self._show_page("models")

    def action_show_diagnostics(self) -> None:
        self._show_page("diagnostics")

    def action_legacy_shell(self) -> None:
        if self._busy:
            self.notify("Сначала дождись завершения задачи.", severity="warning")
            return
        self.exit(result="legacy")

    def action_quit(self) -> None:
        if self._busy:
            self.action_stop_task()
            return
        self.exit(result=None)

    def action_stop_task(self) -> None:
        if self._command_menu_visible:
            self._hide_command_menu()
            return
        if not self._busy:
            return
        if self._operation == "agent":
            self._cancel_requested.set()
            self._set_agent_status("ОСТАНОВКА ПОСЛЕ ТЕКУЩЕГО ШАГА")
            self.notify("Останавливаю агента после текущего шага.", severity="warning")
        else:
            self.notify("Команда среды выполняется; дождись её завершения.", severity="warning")

    def action_focus_prompt(self) -> None:
        self._show_page("chat")

    def action_send_prompt(self) -> None:
        composer = self.query_one("#prompt-input", TextArea)
        prompt = composer.text
        composer.clear()
        self._submit_prompt(prompt)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "nav-overview":
            self._show_page("overview")
        elif button_id == "nav-chat":
            self._show_page("chat")
        elif button_id == "action-chat" or button_id in ("new-chat-button", "new-chat"):
            self._start_new_chat()
        elif button_id == "nav-models" or button_id in ("action-models", "open-model-center"):
            if button_id == "open-model-center":
                self._open_model_center()
            else:
                self._show_page("models")
        elif button_id == "nav-diagnostics":
            self._show_page("diagnostics")
        elif button_id in ("action-legacy", "legacy-shell"):
            self.action_legacy_shell()
        elif button_id == "send-button":
            self.action_send_prompt()
        elif button_id == "activate-model":
            self._activate_selected_model()
        elif button_id == "save-reasoning":
            self._save_reasoning_for_selected()
        elif button_id == "check-cloud-key":
            self._save_cloud_key_from_form()
        elif button_id == "delete-cloud-key":
            self._delete_cloud_key_from_form()
        elif button_id == "activate-prize-key":
            self._activate_prize_key_from_form()

    @on(DataTable.RowSelected, "#model-table")
    def _on_model_row_selected(self, event: DataTable.RowSelected) -> None:
        self._selected_model_id = str(event.row_key.value)
        center = self._center()
        if center is not None:
            self._set_reasoning_select(
                center.model_reasoning_level(self._selected_model_id)
            )
        if self._selected_model_id not in ("free-router", "free-router:auto"):
            self.notify(
                "Модель выбрана. Активируй её кнопкой ниже.",
                severity="information",
            )

    def _open_model_center(self) -> None:
        webbrowser.open(f"http://127.0.0.1:{self.port}/model-center")

    def _activate_selected_model(self) -> None:
        if not self._selected_model_id:
            self.notify("Сначала выбери модель.", severity="warning")
            return
        center = self._center()
        if center is None:
            self.notify("Центр моделей недоступен.", severity="error")
            return
        try:
            if self._selected_model_id == "free-router:auto":
                from vortexcode.bridge.free_llm_router import get_free_router

                get_free_router().set_preferred_model("auto")
                result = center.set_active_model("free-router:auto")
                name = result.get("model", {}).get("name", "Free LLM Pool")
                self.notify(f"Авто-выбор моделей включён: {name}", severity="information")
                self._refresh_models()
                self._refresh_overview()
                return
            if self._selected_model_id.startswith("pool:"):
                node_id = self._selected_model_id.removeprefix("pool:")
                from vortexcode.bridge.free_llm_router import get_free_router

                router = get_free_router()
                node_status = next(
                    (
                        item
                        for item in router.list_nodes_status()
                        if str(item.get("id")) == node_id
                    ),
                    {},
                )
                if (
                    node_status.get("auth_mode") == "bearer_required"
                    and not node_status.get("has_key")
                ):
                    self.notify(
                        f"Для {node_status.get('provider', 'провайдера')} сначала добавь API-ключ.",
                        severity="warning",
                    )
                    return
                message = router.set_preferred_model(node_id)
                center.set_active_model("free-router:auto")
                self.runtime.colab.state.colab_tunnel_url = "auto"
                self.runtime.colab.state.model_name = router.get_preferred_model()
                self.notify(
                    f"{redact_secrets(message)} · Free Router активирован.",
                    severity="information",
                )
                self._refresh_models()
                self._refresh_overview()
                return
            result = center.set_active_model(self._selected_model_id)
            name = result.get("model", {}).get("name", self._selected_model_id)
            self.notify(f"Активная модель: {name}", severity="information")
            self._refresh_models()
            self._refresh_overview()
        except Exception as exc:
            self.notify(redact_secrets(str(exc)), severity="error")

    def _submit_prompt(self, raw_prompt: str) -> None:
        prompt = (raw_prompt or "").strip()
        if not prompt:
            return
        if self._busy:
            self.notify("Агент уже выполняет задачу.", severity="warning")
            return
        self._hide_command_menu()
        self._show_page("chat")
        display_prompt = "/apikey 〈ключ скрыт〉" if prompt.lower().startswith("/apikey ") else (
            "/prize-key 〈ключ скрыт〉" if prompt.lower().startswith(("/prize-key ", "/prize ")) else redact_secrets(prompt)
        )
        self._write_panel("ВЫ", Text(display_prompt, style="#cdd6f4"), "#89b4fa")
        if prompt.startswith("/"):
            self._handle_command(prompt)
            return
        self._launch_agent_task(prompt)

    def _handle_command(self, prompt: str) -> None:
        try:
            parts = shlex.split(prompt)
        except ValueError as exc:
            self._append_error(str(exc))
            return
        command = parts[0].lower()
        args = parts[1:]
        if command == "/connect":
            command = "/mcp"
            args = ["connect"]
        elif command == "/debug":
            command = "/status"
        if command in ("/new", "/new-chat"):
            self._start_new_chat(" ".join(args).strip())
        elif command in ("/update", "/обновить"):
            check_only = bool(args) and args[0].lower() in ("check", "status", "проверка", "статус")
            self._start_self_update(check_only=check_only)
        elif command in ("/help", "/?", "/commands"):
            lines = [
                f"{usage:<44} — {description}" for _name, usage, description, _arg in _COMMAND_MENU
            ]
            lines.append("Старые slash-команды доступны в классической оболочке: /legacy или F12.")
            self._write_panel("КОМАНДЫ", Text("\n".join(lines), style="#cdd6f4"), "#89b4fa")
        elif command == "/status":
            center = self._center()
            lines = [
                f"Режим: {self.harness_mode}",
                f"Модель: {self._active_model_label()}",
                f"Рабочая папка: {getattr(getattr(self.runtime, 'env', None), 'cwd', self.workspace_dir)}",
            ]
            if center is not None and hasattr(center, "aaron_state"):
                try:
                    a = center.aaron_state()
                    mcp = a.get("mcp") or {}
                    lines.extend(
                        [
                            f"Аарон АИ: {'активна' if a.get('active') else 'не активна'} · ключ: {'сохранён' if a.get('key_present') else 'нет'}",
                            f"MCP: {mcp.get('connected', 0)}/{mcp.get('configured', 0)} серверов · инструментов {len(mcp.get('tools') or [])}",
                            f"Купоны: {a.get('coupon_url') or 'ссылка не настроена'}",
                        ]
                    )
                except Exception as exc:
                    lines.append(f"Статус «Аарон АИ»: {redact_secrets(str(exc))}")
            self._write_panel("СТАТУС", Text("\n".join(lines), style="#cdd6f4"), "#89b4fa")
        elif command == "/cd":
            target_raw = " ".join(args).strip()
            if not target_raw:
                self.notify("Использование: /cd <путь>", severity="warning")
                return
            env = getattr(self.runtime, "env", None)
            base = Path(getattr(env, "cwd", self.workspace_dir))
            target = Path(target_raw).expanduser()
            if not target.is_absolute():
                target = base / target
            try:
                target = target.resolve()
            except OSError as exc:
                self._append_error(f"Путь недоступен: {exc}")
                return
            if not target.is_dir():
                self.notify(f"Каталог не найден: {target}", severity="error")
                return
            if env is not None:
                env.cwd = target
                env.workspace_dir = target
            self.workspace_dir = target
            self._refresh_overview()
            self.notify(f"Рабочая папка: {target}", severity="information")
        elif command == "/agents":
            env = getattr(self.runtime, "env", None)
            orchestrator = getattr(env, "orchestrator", None)
            if orchestrator is None:
                self.notify("Оркестратор субагентов недоступен.", severity="warning")
            else:
                status = orchestrator.get_status()
                lines = [
                    f"Субагенты: {'включены' if status.get('enabled') else 'выключены'} · пайплайн по умолчанию: {status.get('default_pipeline')}",
                ]
                for role in status.get("roles_spec") or []:
                    mark = "●" if role.get("enabled") else "○"
                    lines.append(
                        f"{mark} {role.get('name'):<10} {role.get('title')} — {role.get('description')}"
                    )
                pipelines = ", ".join((status.get("available_pipelines") or {}).keys())
                if pipelines:
                    lines.append(f"Пайплайны: {pipelines}")
                self._write_panel("СУБАГЕНТЫ", Text("\n".join(lines), style="#cdd6f4"), "#89b4fa")
        elif command in ("/exit", "/quit"):
            self.exit(result=None)
        elif command == "/legacy":
            self.action_legacy_shell()
        elif command in ("/clear", "/clear-chat"):
            self.query_one("#transcript", RichLog).clear()
        elif command == "/mode":
            if not args:
                self.notify(f"Текущий режим: {self.harness_mode}", severity="information")
            elif args[0].lower() in _MODES:
                self.harness_mode = args[0].lower()
                self.runtime.harness_mode = self.harness_mode
                self._refresh_overview()
                self.notify(f"Режим: {self.harness_mode}", severity="information")
            else:
                self.notify(f"Допустимые режимы: {', '.join(_MODES)}", severity="warning")
        elif command == "/plan":
            self.runtime.ui_mode = "plan"
            self._refresh_overview()
            self.notify("Режим плана: инструменты изменения файлов не вызываются.", severity="information")
            if args:
                self._launch_agent_task(" ".join(args))
        elif command == "/build":
            self.runtime.ui_mode = "build"
            self._refresh_overview()
            self.notify("Режим сборки включён.", severity="information")
            if args:
                self._launch_agent_task(" ".join(args))
        elif command in ("/models", "/center"):
            self._show_page("models")
        elif command == "/model":
            if args:
                self._selected_model_id = " ".join(args)
                self._activate_selected_model()
            else:
                self._show_page("models")
        elif command == "/web":
            self._open_model_center()
        elif command == "/attach":
            self._attach_path(" ".join(args))
        elif command == "/apikey":
            if len(args) < 2:
                self._show_page("models")
                self.notify("Введи /apikey <провайдер> <ключ> или используй скрытое поле в разделе Модели.", severity="information")
            elif args[1].lower() in ("clear", "delete", "удалить"):
                self._set_busy(True)
                self._delete_cloud_api_key(args[0])
            else:
                self._start_cloud_key_check(args[0], " ".join(args[1:]))
        elif command == "/prize-key" or command == "/prize":
            if not args:
                self._show_page("models")
                self.notify("Вставь ключ: /prize-key <мой фирменный ключ> или используй поле «Призовые ключи».", severity="information")
            else:
                self._start_prize_key_activation("".join(args))
        elif command == "/mcp":
            try:
                from vortexcode.mcp import get_mcp_manager

                manager = get_mcp_manager()
                if args and args[0].lower() in ("connect", "подключить"):
                    status = manager.activate_configured()
                else:
                    status = manager.status()
                lines = [f"MCP: серверов {status.get('connected', 0)}/{status.get('configured', 0)}, инструментов {len(status.get('tools') or [])}"]
                for srv in status.get("servers") or []:
                    lines.append(f"• {srv['name']} ({srv['transport']} → {srv.get('target') or '—'}): {'подключён' if srv.get('connected') else (srv.get('error') or 'не подключён')}")
                self._write_panel("MCP", Text("\n".join(lines), style="#cdd6f4"), "#89b4fa")
                self._refresh_sidebar_info()
            except Exception as exc:
                self._append_error(f"MCP: {redact_secrets(str(exc))}")
        elif command == "/run":
            task = " ".join(args).strip()
            if task:
                self._launch_agent_task(task)
            else:
                self.notify("Использование: /run <задача>", severity="warning")
        else:
            self._write_panel(
                "КЛАССИЧЕСКАЯ КОМАНДА",
                Text(
                    f"{command} не поддерживается в Textual-оболочке. "
                    "Открой классическую оболочку через /legacy или F12.",
                    style="#f9e2af",
                ),
                "#f9e2af",
            )
            self.notify(
                f"Команда {command} доступна в классической оболочке (/legacy или F12).",
                severity="information",
            )

    def _launch_agent_task(self, prompt: str) -> None:
        if self._busy:
            self.notify("Агент уже выполняет задачу.", severity="warning")
            return
        self._operation = "agent"
        self._cancel_requested.clear()
        self._pending_prompt_tokens = self._estimate_text_tokens(str(prompt or ""))
        self._set_busy(True)
        self._run_agent_task(prompt)

    def _attach_path(self, raw_path: str) -> None:
        if not raw_path:
            self.notify("Использование: /attach <путь>", severity="warning")
            return
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = Path(getattr(self.runtime.env, "cwd", self.workspace_dir)) / path
        try:
            record = self.runtime.env.attachments.attach_path(str(path.resolve()))
        except Exception as exc:
            self._append_error(f"Не удалось прикрепить файл: {redact_secrets(str(exc))}")
            return
        name = getattr(record, "name", path.name)
        self._write_panel("ВЛОЖЕНИЕ", Text(f"Добавлено: {name}", style="#a6e3a1"), "#a6e3a1")
        self._refresh_overview()

    def _write_panel(self, title: str, content: Any, border: str) -> None:
        self.query_one("#transcript", RichLog).write(
            Panel(content, title=title, border_style=border, padding=(0, 1))
        )

    def _append_error(self, message: str) -> None:
        self._write_panel("ОШИБКА", Text(redact_secrets(message), style="#f38ba8"), "#f38ba8")

    def _set_agent_status(self, message: str) -> None:
        self.query_one("#chat-title", Static).update(
            Text(f"СЕССИЯ  /  {self.harness_mode.upper()}  /  {message}", style="#b4befe")
        )
        if self._busy:
            stage = message
            if message == "ВЫПОЛНЯЕТСЯ":
                stage = "Анализирую задачу"
            elif "шаг" in message.lower():
                stage = message.replace("Выполняется", "Размышляю")
            elif message.startswith("ОСТАНОВКА"):
                stage = "Останавливаюсь после текущего шага"
            self._set_thinking_stage(stage)

    def _set_thinking_stage(self, stage: str) -> None:
        if not self._busy or not stage:
            return
        try:
            self.query_one("#thinking-panel", _ThinkingIndicator).set_stage(stage)
        except Exception:
            pass

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.query_one("#prompt-input", TextArea).disabled = busy
        self.query_one("#send-button", Button).disabled = busy
        try:
            thinking = self.query_one("#thinking-panel", _ThinkingIndicator)
        except Exception:
            thinking = None
        if busy:
            if thinking is not None:
                if self._operation == "agent":
                    stage = "Анализирую задачу"
                elif self._operation == "update":
                    stage = "Проверяю обновления"
                else:
                    stage = "Выполняю операцию"
                thinking.start(stage)
            self._refresh_sidebar_info()
        else:
            if thinking is not None:
                thinking.stop()
            self._pending_prompt_tokens = 0
            self._operation = None
            self._set_agent_status("ГОТОВО")
            self._refresh_overview()

    def _post_from_worker(self, callback: Callable[..., Any], *args: Any) -> None:
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:
            # The worker may finish while Textual is already shutting down.
            pass

    def _append_event(self, title: str, content: Any, border: str) -> None:
        self._write_panel(title, content, border)

    def _execute_prompt(self, prompt: str) -> str:
        if self._task_runner is not None:
            return str(self._task_runner(prompt, self.harness_mode))

        from vortexcode.agent.agents import DefaultAgent
        from vortexcode.agent.conversation import (
            is_conversational_request,
            is_new_file_request,
            suggested_filename,
        )
        from vortexcode.agent.mode_prompts import apply_mode_overrides
        from vortexcode.agent.problem_statement import (
            CyberTargetStatement,
            MultimodalAttachmentStatement,
            TextProblemStatement,
        )
        from vortexcode.bridge.free_llm_router import get_free_router
        from vortexcode.formatting import clean_model_text
        from vortexcode.model_center import get_center
        from vortexcode.projects.packager import (
            finalize_project,
            prepare_project,
            project_name_for,
        )
        from vortexcode.run.run_shell import (
            _chat_messages,
            _looks_like_document_task,
            _project_context,
        )

        runtime = self.runtime
        env = runtime.env
        # Textual TUI keeps the explicitly selected chat. Automatic chat
        # switching mid-conversation silently dropped the context.

        center = get_center()
        try:
            active_model = center.resolve_active_model()
        except Exception:
            active_model = None
        if runtime.ui_mode == "plan":
            system = (
                "You are VortexCode in PLAN mode. Give a clear ordered plan; "
                "do not call tools or modify files. Respond in the user's language."
            )
            context = _project_context(runtime)
            result = center.chat(
                _chat_messages(runtime, prompt + (f"\n\n{context}" if context else ""), system)
            )
            plan = clean_model_text(str(result.get("content") or "")).strip()
            if not plan:
                raise RuntimeError("The model returned an empty plan.")
            runtime.last_plan = plan
            return plan

        if is_conversational_request(prompt) and self.harness_mode not in ("cybersec", "audit"):
            system = (
                "You are VortexCode, a concise and helpful coding assistant. "
                "This is ordinary conversation: do not modify files or call tools."
            )
            result = center.chat(_chat_messages(runtime, prompt, system))
            reply = clean_model_text(str(result.get("content") or "")).strip()
            if reply:
                try:
                    env.memory.add_turn(prompt, reply)
                except Exception:
                    pass
                return reply

        task_text = prompt
        project = None
        previous_dirs: tuple[Any, Any] | None = None
        previous_open_file = getattr(env, "open_file", None)
        entry_hint = suggested_filename(prompt) if is_new_file_request(prompt) else ""
        if is_new_file_request(prompt):
            project = prepare_project(project_name_for(prompt))
            previous_dirs = (env.desktop_dir, env.cwd)
            env.desktop_dir = Path(project.directory)
            env.cwd = Path(project.directory)
            env.open_file = None
            task_text += (
                f"\n\nCreate this as a new project in {project.directory}; "
                "do not modify unrelated existing workspaces."
            )

        files_before = set(env.edited_files)
        try:
            cfg = runtime.load_agent_config(self.harness_mode)
            cfg.fail_fast = bool(getattr(runtime, "fail_fast", False))
            if cfg.fail_fast:
                cfg.max_requeries = 0
            elif not cfg.max_requeries:
                cfg.max_requeries = 3
            if (
                self.harness_mode not in ("cybersec", "audit", "math-lean")
                and _looks_like_document_task(task_text)
            ):
                cfg = apply_mode_overrides(cfg, "docs")

            colab_url = str(getattr(runtime.colab.state, "colab_tunnel_url", "") or "")
            if colab_url.startswith(("http://", "https://")):
                if hasattr(cfg.model, "colab_url"):
                    cfg.model.colab_url = colab_url
                model_name = getattr(runtime.colab.state, "model_name", None)
                if model_name and hasattr(cfg.model, "name"):
                    cfg.model.name = model_name
            elif active_model is None or getattr(active_model, "source", "") == "free-router":
                if hasattr(cfg.model, "colab_url"):
                    cfg.model.colab_url = "auto"
                model_name = get_free_router().get_preferred_model() or "auto"
                if model_name and hasattr(cfg.model, "name"):
                    cfg.model.name = model_name

            agent = DefaultAgent.from_config(cfg)
            agent.add_hook(_TextualAgentHook(self))
            if self.harness_mode == "cybersec":
                statement = CyberTargetStatement(text=task_text, category="ctf")
            elif env.attachments.records:
                statement = MultimodalAttachmentStatement(text=task_text)
            else:
                statement = TextProblemStatement(text=task_text)

            result = agent.run(
                env=env,
                problem_statement=statement,
                output_dir=runtime.trajectories_dir,
                interactive_shell=False,
            )
            submission = clean_model_text(str(result.info.get("submission") or "")).strip()
            changed = sorted(set(env.edited_files) - files_before)
            if project is not None:
                package = finalize_project(
                    project.name,
                    project.directory,
                    entry=entry_hint or None,
                    extra_files=changed,
                )
                launcher = Path(package.launcher).name if package.launcher else "—"
                submission += (
                    f"\n\nПроект готов: {package.name}\n"
                    f"Расположение: {package.directory}\nЗапускатель: {launcher}"
                )
            if not submission:
                submission = f"Задача завершена ({result.info.get('exit_status', 'unknown')})."
            return redact_secrets(submission)
        finally:
            if previous_dirs is not None:
                env.desktop_dir, env.cwd = previous_dirs
                env.open_file = previous_open_file

    @work(thread=True, exclusive=True, group="agent")
    def _run_agent_task(self, prompt: str) -> None:
        try:
            self._post_from_worker(self._set_agent_status, "ВЫПОЛНЯЕТСЯ")
            response = self._execute_prompt(prompt)
            self._post_from_worker(self._set_thinking_stage, "Формирую ответ")
            self._post_from_worker(self._append_assistant, response)
        except KeyboardInterrupt:
            self._post_from_worker(
                self._append_event,
                "ЗАДАЧА ОСТАНОВЛЕНА",
                Text("Агент остановлен после текущего шага.", style="#f9e2af"),
                "#f9e2af",
            )
        except Exception as exc:
            self._post_from_worker(
                self._append_error,
                f"Ошибка задачи агента: {redact_secrets(str(exc))}",
            )
        finally:
            self._post_from_worker(self._set_busy, False)

    def _append_assistant(self, response: str) -> None:
        safe = redact_secrets(response).strip() or "Задача завершена без текстового ответа."
        self._write_panel("VORTEXCODE", Markdown(safe), "#a6e3a1")
