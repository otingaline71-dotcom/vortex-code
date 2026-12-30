from __future__ import annotations

import asyncio
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.widgets import ContentSwitcher, DataTable, Input, Select, Static, TextArea

from vortexcode.launcher.options import LaunchOptions
from vortexcode.launcher.parser import build_parser
from vortexcode.launcher.services import ShellService
from vortexcode.run.textual_shell import VortexTextualApp


class _Memory:
    def __init__(self) -> None:
        self.switched: list[str] = []
        self.created: list[str | None] = []
        self.chats = [
            {
                "num": 2,
                "id": "chat_2",
                "title": "Second session",
                "turns": 4,
                "files": 2,
                "updated_at": "2026-12-22 10:00:00",
                "last_preview": "latest task",
                "active": True,
            },
            {
                "num": 1,
                "id": "chat_1",
                "title": "First chat",
                "turns": 2,
                "files": 1,
                "updated_at": "2026-12-21 09:00:00",
                "last_preview": "hello",
                "active": False,
            },
        ]

    def get_summary_stats(self) -> dict[str, object]:
        return {
            "chat_num": 2,
            "chat_title": "Second session",
            "turns": 4,
            "pinned_files": [],
            "recent_turns": [],
        }

    def list_chats(self) -> list[dict[str, object]]:
        return list(self.chats)

    def switch_chat(self, target: str) -> dict[str, object]:
        self.switched.append(target)
        for chat in self.chats:
            chat["active"] = chat["id"] == target
        return {"chat_num": 1, "chat_title": "First chat"}

    def create_chat(self, title: str | None = None) -> dict[str, object]:
        self.created.append(title)
        label = title or f"Чат #{len(self.chats) + 1}"
        new_chat = {
            "num": len(self.chats) + 1,
            "id": f"chat_{len(self.chats) + 1}",
            "title": label,
            "turns": 0,
            "files": 0,
            "updated_at": "2026-12-25 20:45:00",
            "last_preview": "",
            "active": True,
        }
        for chat in self.chats:
            chat["active"] = False
        self.chats.append(new_chat)
        return {"chat_num": new_chat["num"], "chat_title": label}


class _Registry:
    def __init__(self) -> None:
        self.active_model_id = "model-test"
        self.models = [
            SimpleNamespace(
                id="model-test",
                name="Test model",
                source="local",
                status="ready",
            )
        ]

    def list(self) -> list[SimpleNamespace]:
        return self.models

    def get_active(self) -> SimpleNamespace:
        return self.models[0]


class _ModelCenter:
    def __init__(self) -> None:
        self.registry = _Registry()

    def set_active_model(self, model_id: str) -> dict[str, object]:
        self.registry.active_model_id = model_id
        model = next(item for item in self.registry.models if item.id == model_id)
        return {"model": {"name": model.name, "id": model.id}}

    @staticmethod
    def model_reasoning_level(_model_id: str, **_kwargs) -> str:
        return "medium"

    @staticmethod
    def cloud_providers() -> list[dict[str, object]]:
        return []


class _CloudModelCenter(_ModelCenter):
    def __init__(self) -> None:
        super().__init__()
        self.saved_key = ""
        self.refreshed = False

    def cloud_providers(self) -> list[dict[str, object]]:
        return [
            {
                "provider": "Groq",
                "has_key": False,
                "models_count": 1,
                "models": [{"model": "groq/test-model"}],
            }
        ]

    def save_cloud_key(self, provider: str, key: str) -> dict[str, object]:
        assert provider == "Groq"
        self.saved_key = key
        return {"ok": True}

    def refresh_cloud_catalog(self) -> dict[str, object]:
        self.refreshed = True
        return {"added": 1}


def _runtime(workspace: Path) -> SimpleNamespace:
    workspace.mkdir(parents=True, exist_ok=True)
    env = SimpleNamespace(
        workspace_dir=workspace,
        cwd=workspace,
        last_sandbox_passed=True,
        memory=_Memory(),
        attachments=SimpleNamespace(records=[]),
        plugin_manager=SimpleNamespace(list_plugins=lambda: []),
    )
    return SimpleNamespace(
        env=env,
        colab=SimpleNamespace(
            state=SimpleNamespace(colab_tunnel_url="auto", model_name="auto")
        ),
        ui_mode="build",
        reasoning_level="medium",
        fail_fast=False,
        load_agent_config=lambda _mode: None,
    )


def test_textual_workspace_navigation_and_model_table(tmp_path: Path) -> None:
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            pages = app.query_one("#pages", ContentSwitcher)
            assert pages.current == "page-overview"

            await pilot.click("#nav-chat")
            assert pages.current == "page-chat"
            await pilot.press("ctrl+3")
            assert pages.current == "page-models"

            table = app.query_one("#model-table", DataTable)
            assert table.row_count >= 1

            await pilot.press("ctrl+4")
            assert pages.current == "page-diagnostics"
            await pilot.press("ctrl+1")
            assert pages.current == "page-overview"

    asyncio.run(exercise())


def test_textual_keyboard_shortcuts_switch_pages(tmp_path: Path) -> None:
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            pages = app.query_one("#pages", ContentSwitcher)
            await pilot.press("ctrl+2")
            assert pages.current == "page-chat"
            await pilot.press("ctrl+3")
            assert pages.current == "page-models"
            await pilot.press("ctrl+4")
            assert pages.current == "page-diagnostics"
            await pilot.press("ctrl+1")
            assert pages.current == "page-overview"

    asyncio.run(exercise())


def test_model_activation_button_is_visible_and_activates_selected_model(
    tmp_path: Path,
) -> None:
    center = _ModelCenter()
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=center,
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            button = app.query_one("#activate-model")
            assert str(button.label) == "Активировать модель"
            await pilot.click("#activate-model")
            assert center.registry.active_model_id == "model-test"

    asyncio.run(exercise())


def test_sessions_panel_lists_chats_and_switches_on_row_select(
    tmp_path: Path,
) -> None:
    memory = _Memory()
    runtime = _runtime(tmp_path / "workspace")
    runtime.env.memory = memory
    app = VortexTextualApp(
        runtime,
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)):
            table = app.query_one("#session-table", DataTable)
            assert table.row_count == 2
            app._on_session_row_selected(
                SimpleNamespace(row_key=SimpleNamespace(value="chat_1"))
            )
            assert memory.switched == ["chat_1"]
            refreshed = app.runtime.env.memory.list_chats()
            assert refreshed[1]["active"] is True

    asyncio.run(exercise())


def test_f12_returns_to_classic_shell(tmp_path: Path) -> None:
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("f12")

    asyncio.run(exercise())
    assert app.return_value == "legacy"


def test_unported_legacy_command_offers_classic_shell_handoff(tmp_path: Path) -> None:
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )
    notices: list[str] = []
    app.notify = lambda message, **_kwargs: notices.append(str(message))

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)):
            app._handle_command("/tasks")

    asyncio.run(exercise())
    assert notices
    assert "/legacy" in notices[-1]
    assert not app._busy


def test_enter_sends_message_and_shift_enter_adds_newline(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    runtime = _runtime(tmp_path / "workspace")
    app = VortexTextualApp(
        runtime,
        workspace_dir=tmp_path / "workspace",
        task_runner=lambda prompt, mode: calls.append((prompt, mode)) or "ok",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+2")
            area = app.query_one("#prompt-input", TextArea)
            area.focus()
            area.text = "строка 1"
            await pilot.press("shift+enter")
            await pilot.press("shift+enter")
            await pilot.pause(0.1)
            assert "\n" in area.text
            assert calls == []
            area.text = "привет по Enter"
            await pilot.press("enter")
            await pilot.pause(0.25)
            assert calls == [("привет по Enter", "hybrid")]
            assert area.text == ""

    asyncio.run(exercise())


def test_new_chat_command_and_button_reset_session(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path / "workspace")
    app = VortexTextualApp(
        runtime,
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )
    memory = runtime.env.memory

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            assert app.TITLE == "Аарон АИ"
            await pilot.press("ctrl+2")
            area = app.query_one("#prompt-input", TextArea)
            area.text = "/new Тестовый чат"
            await pilot.pause(0.15)
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert memory.created[-1] == "Тестовый чат"
            assert app.query_one("#pages", ContentSwitcher).current == "page-chat"
            assert area.text == ""
            await pilot.click("#new-chat-button")
            await pilot.pause(0.2)
            assert len(memory.created) == 2
            await pilot.press("ctrl+1")
            await pilot.click("#action-chat")
            await pilot.pause(0.2)
            assert len(memory.created) == 3

    asyncio.run(exercise())


def test_update_command_notifies_about_github_update(tmp_path: Path, monkeypatch) -> None:
    import vortexcode.tools.self_update as self_update

    calls: list[bool] = []

    def fake_run_self_update(env=None, repo_root=None, *, check_only=False, reinstall=True):
        calls.append(check_only)
        report = self_update.UpdateReport(
            repo_root=tmp_path,
            remote_url="https://github.com/otingaline71-dotcom/vortex-code.git",
            local_commit="aaaaaaaaaaaa",
            remote_commit="bbbbbbbbbbbb",
            behind=1,
            latest_subject="feat: new upstream commit",
        )
        report.add("git fetch", "ok", "upstream origin/main; доступно новых коммитов: 1")
        return report

    monkeypatch.setattr(self_update, "run_self_update", fake_run_self_update)
    runtime = _runtime(tmp_path / "workspace")
    app = VortexTextualApp(
        runtime,
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )
    notices: list[str] = []
    panels: list[str] = []
    app.notify = lambda message, **_kwargs: notices.append(str(message))
    original_write_panel = app._write_panel

    def capture_panel(title: str, content, border: str) -> None:
        panels.append(str(title))
        original_write_panel(title, content, border)

    app._write_panel = capture_panel

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+2")
            area = app.query_one("#prompt-input", TextArea)
            area.focus()
            area.text = "/update check"
            await pilot.pause(0.15)
            await pilot.press("enter")
            await pilot.pause(0.4)
            assert calls == [True]
            assert any("Найдено обновлений: 1" in note for note in notices)
            assert any("НАЙДЕНО ОБНОВЛЕНИЕ" in title for title in panels)

    asyncio.run(exercise())


def test_slash_command_menu_filters_selects_and_executes(tmp_path: Path) -> None:
    from textual.widgets import Static

    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+2")
            area = app.query_one("#prompt-input", TextArea)
            area.focus()
            area.text = "/"
            await pilot.pause(0.15)
            menu = app.query_one("#command-menu", Static)
            assert app._command_menu_visible
            assert "visible" in menu.classes
            assert "/help" in [item[0] for item in app._command_items]
            assert any(item[0] == "/prize-key" for item in app._command_items)

            area.text = "/mo"
            await pilot.pause(0.15)
            assert [item[0] for item in app._command_items] == ["/mode", "/models", "/model"]
            await pilot.press("down")
            await pilot.press("tab")
            await pilot.pause(0.15)
            assert area.text == "/models"
            assert not app._command_menu_visible

            before = len(app.query_one("#transcript").lines)
            area.text = "/help"
            await pilot.pause(0.15)
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert area.text == ""
            assert not app._command_menu_visible
            assert len(app.query_one("#transcript").lines) > before

            area.text = "/"
            await pilot.pause(0.15)
            assert app._command_menu_visible
            await pilot.press("escape")
            await pilot.pause(0.15)
            assert not app._command_menu_visible
            assert app.is_running

    asyncio.run(exercise())


def test_textual_chat_uses_injected_task_runner(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def fake_task(prompt: str, mode: str) -> str:
        calls.append((prompt, mode))
        return "Test response"

    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        task_runner=fake_task,
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.click("#nav-chat")
            app.query_one("#prompt-input").text = "hello from test"
            await pilot.press("ctrl+enter")
            await pilot.pause(0.2)
            assert calls == [("hello from test", "hybrid")]
            assert not app._busy

    asyncio.run(exercise())


def test_sidebar_shows_session_context_usage_and_mcp_status(tmp_path: Path, monkeypatch) -> None:
    class FakeMCPManager:
        def status(self) -> dict[str, object]:
            return {
                "configured": 2,
                "connected": 1,
                "servers": [
                    {
                        "name": "code-search-rag",
                        "connected": True,
                        "enabled": True,
                        "error": "",
                    },
                    {
                        "name": "other-server",
                        "connected": False,
                        "enabled": True,
                        "error": "",
                    },
                ],
            }

    import vortexcode.mcp as mcp_mod

    monkeypatch.setattr(mcp_mod, "get_mcp_manager", lambda: FakeMCPManager())
    center = _ModelCenter()
    center.registry.models[0].context_window = 100000
    runtime = _runtime(tmp_path / "workspace")
    memory = runtime.env.memory
    memory.get_summary_stats = lambda: {
        "chat_num": 2,
        "chat_title": "Портирование функционала opencode в проект",
        "turns": 4,
        "pinned_files": [],
        "recent_turns": [{"user": "x" * 100, "ai": "y" * 200}],
    }
    app = VortexTextualApp(
        runtime,
        workspace_dir=tmp_path / "workspace",
        model_center=center,
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.pause(0.1)
            widget = app.query_one("#sidebar-status", Static)
            rendered = str(widget.render())
            assert "Портирование" in rendered
            assert "Context" in rendered
            assert "tokens" in rendered
            assert re.search(r"(\d+|<\d+)% used", rendered)
            assert "MCP" in rendered
            assert "code-search-rag" in rendered
            assert "Connected" in rendered
            assert "other-server" in rendered
            assert "Offline" in rendered
            assert "●" in rendered and "○" in rendered
            assert widget.size.height >= 10

    asyncio.run(exercise())


def test_links_bar_open_copy_one_click_and_clear(tmp_path: Path, monkeypatch) -> None:
    import vortexcode.desktop as desktop_mod

    opened: list[str] = []
    copied: list[str] = []
    monkeypatch.setattr(
        desktop_mod, "open_in_browser", lambda url: opened.append(url) or True
    )
    monkeypatch.setattr(
        desktop_mod, "set_clipboard_text", lambda text: copied.append(text) or True
    )
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )
    notices: list[str] = []
    app.notify = lambda message, **_kwargs: notices.append(str(message))

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+2")
            app._append_assistant(
                "Сайт готов: https://example.com/demo?x=1 и https://example.org/docs."
            )
            await pilot.pause(0.1)
            bar = app.query_one("#links-bar", Static)
            assert bar.display
            rendered = str(bar.render())
            assert "https://example.com/demo?x=1" in rendered
            assert "https://example.org/docs" in rendered
            assert "копировать" in rendered
            assert app._chat_links == [
                "https://example.com/demo?x=1",
                "https://example.org/docs",
            ]

            await bar.action_link("https://example.com/demo?x=1")
            await bar.action_copy_link("https://example.com/demo?x=1")
            assert opened == ["https://example.com/demo?x=1"]
            assert copied == ["https://example.com/demo?x=1"]
            assert any("Открываю ссылку" in note for note in notices)
            assert any("Ссылка скопирована" in note for note in notices)

            app._clear_links()
            await pilot.pause(0.05)
            assert not bar.display
            assert app._chat_links == []

    asyncio.run(exercise())


def test_thinking_indicator_animates_and_hides_when_done(tmp_path: Path) -> None:
    release = threading.Event()

    def slow_task(_prompt: str, _mode: str) -> str:
        release.wait(timeout=3)
        return "готово"

    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        task_runner=slow_task,
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+2")
            indicator = app.query_one("#thinking-panel", Static)
            assert "active" not in indicator.classes
            area = app.query_one("#prompt-input", TextArea)
            area.text = "подумай над задачей"
            try:
                await pilot.press("ctrl+enter")
                await pilot.pause(0.25)
                assert app._busy
                assert "active" in indicator.classes
                first = str(indicator.render())
                assert "Анализирую задачу" in first or "Размышляю" in first
                await pilot.pause(0.22)
                second = str(indicator.render())
                assert first != second
                app._set_thinking_stage("Размышляю · шаг 1")
                assert "шаг 1" in str(indicator.render())
            finally:
                release.set()
            await pilot.pause(0.35)
            assert not app._busy
            assert "active" not in indicator.classes

    asyncio.run(exercise())


def test_build_command_launches_agent_and_restores_idle_state(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    runtime = _runtime(tmp_path / "workspace")
    app = VortexTextualApp(
        runtime,
        workspace_dir=tmp_path / "workspace",
        task_runner=lambda prompt, mode: calls.append((prompt, mode)) or "done",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            app.query_one("#prompt-input").text = "/build compile project"
            await pilot.press("ctrl+enter")
            await pilot.pause(0.2)
            assert calls == [("compile project", "hybrid")]
            assert runtime.ui_mode == "build"
            assert app._operation is None
            assert not app._busy

    asyncio.run(exercise())


def test_stop_shortcut_requests_agent_cancellation(tmp_path: Path) -> None:
    from vortexcode.run.textual_shell import _TextualAgentHook

    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)):
            app._operation = "agent"
            app._busy = True
            app.action_stop_task()
            assert app._cancel_requested.is_set()
            with pytest.raises(KeyboardInterrupt):
                _TextualAgentHook(app).on_step_start()

    asyncio.run(exercise())


class _PrizeModelCenter(_ModelCenter):
    @staticmethod
    def aaron_state() -> dict[str, object]:
        return {
            "active": True,
            "ready": True,
            "key_present": True,
            "expires_at": 1801228906.0,
            "valid_until": "29.01.2027",
            "days_left": 30.2,
            "expired": False,
            "coupon_url": "https://gift.example.test",
            "mcp": {"connected": 2, "configured": 2, "tools": [1, 2]},
        }


def test_prize_status_shows_validity_and_coupon_url_without_clipping(tmp_path: Path) -> None:
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_PrizeModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 44)) as pilot:
            await pilot.press("ctrl+3")
            await pilot.pause(0.1)
            widget = app.query_one("#prize-key-result", Static)
            rendered = str(widget.render())
            assert "действует до: 29.01.2027" in rendered
            assert "Страница купона: https://gift.example.test" in rendered
            assert widget.region.height >= 4

    asyncio.run(exercise())


def test_api_key_form_checks_and_saves_without_echoing_secret(tmp_path: Path) -> None:
    center = _CloudModelCenter()
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=center,
        task_runner=lambda _prompt, _mode: "ok",
    )
    secret = "sk-test-secret-value"

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            provider = app.query_one("#cloud-provider", Select)
            api_key = app.query_one("#cloud-api-key", Input)
            assert provider.value == "Groq"
            api_key.value = secret
            app._save_cloud_key_from_form()
            await pilot.pause(0.25)
            result = str(app.query_one("#cloud-key-result", Static).render())
            assert center.saved_key == secret
            assert center.refreshed
            assert secret not in result

    asyncio.run(exercise())


def test_legacy_ui_flag_is_preserved_in_launch_options() -> None:
    args = build_parser().parse_args(["--legacy-ui"])
    options = LaunchOptions.from_args(args)
    assert options.legacy_ui is True


def test_shell_service_starts_textual_on_interactive_terminal(
    tmp_path: Path, monkeypatch
) -> None:
    class TTY:
        @staticmethod
        def isatty() -> bool:
            return True

    calls: list[str] = []

    class FakeApp:
        def __init__(self, *_args, **_kwargs) -> None:
            calls.append("constructed")

        def run(self) -> None:
            calls.append("run")
            return None

    from vortexcode.run import textual_shell

    monkeypatch.setattr(sys, "stdin", TTY())
    monkeypatch.setattr(sys, "stdout", TTY())
    monkeypatch.setattr(textual_shell, "VortexTextualApp", FakeApp)

    service = ShellService(LaunchOptions(workspace_dir=tmp_path))
    service.run(runtime=SimpleNamespace())

    assert calls == ["constructed", "run"]


def test_shell_service_keeps_legacy_prompt_for_non_tty(
    tmp_path: Path, monkeypatch
) -> None:
    from vortexcode.run import run_shell

    calls: list[str] = []
    monkeypatch.setattr(
        run_shell,
        "run_interactive_shell",
        lambda **_kwargs: calls.append("legacy"),
    )
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: False))

    ShellService(LaunchOptions(workspace_dir=tmp_path)).run(runtime=SimpleNamespace())

    assert calls == ["legacy"]


def test_textual_3d_games_tab_runs_editor_and_deletes(
    tmp_path: Path, monkeypatch
) -> None:
    from vortexcode.three_d.manager import ThreeDGameManager

    games_root = tmp_path / "games3d"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(games_root))
    opened: list[tuple[str, str]] = []
    import vortexcode.desktop as desktop

    monkeypatch.setattr(ThreeDGameManager, "_server_ready", lambda self, port: False)
    monkeypatch.setattr(
        desktop,
        "open_with_default",
        lambda path: opened.append(("file", str(path))) or True,
    )
    monkeypatch.setattr(
        "webbrowser.open",
        lambda url, new=0, autoraise=True: opened.append(("url", str(url))) or True,
    )
    manager = ThreeDGameManager(games_root)
    manager.create_game(
        "Тестовая 3D",
        scene={
            "title": "Custom",
            "goal": "showcase",
            "objects": [
                {
                    "id": "custom_obj",
                    "kind": "box",
                    "position": [0, 1, 0],
                    "scale": [2, 2, 2],
                    "color": "#89b4fa",
                    "solid": False,
                }
            ],
        },
    )

    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            pages = app.query_one("#pages", ContentSwitcher)
            await pilot.press("ctrl+5")
            assert pages.current == "page-3d"
            await pilot.click("#tab-3d-games")
            await pilot.pause(0.05)

            table = app.query_one("#games3d-table", DataTable)
            assert table.row_count == 1
            assert app._selected_game3d_slug == "testovaya-3d"

            await pilot.click("#run-3d-game")
            await pilot.pause(0.05)
            assert opened and opened[-1][0] == "file"
            assert "testovaya-3d" in opened[-1][1]

            await pilot.click("#open-3d-editor")
            await pilot.pause(0.05)
            assert opened[-1] == ("url", "http://127.0.0.1:8765/3d")

            await pilot.click("#delete-3d-game")
            await pilot.pause(0.1)
            assert table.row_count == 0
            assert not (games_root / "testovaya-3d").exists()

    asyncio.run(exercise())


async def _wait_until_idle(app: VortexTextualApp, pilot, attempts: int = 80) -> None:
    for _ in range(attempts):
        if not app._busy:
            return
        await pilot.pause(0.05)
    assert not app._busy


def _ai_scene_payload(object_id: str, goal: str = "showcase") -> dict:
    objects = [
        {
            "id": object_id,
            "kind": "sphere",
            "position": [0, 1.5, 0],
            "scale": [1, 1, 1],
            "color": "#cba6f7",
            "spin": 40,
            "solid": False,
        }
    ]
    if goal == "shooter":
        objects.append(
            {
                "id": "ai_enemy_test",
                "kind": "box",
                "position": [0, 0.9, -3],
                "scale": [0.8, 1.8, 0.6],
                "color": "#f38ba8",
                "enemy": True,
                "solid": False,
            }
        )
    return {
        "title": "Уникальная ИИ-сцена",
        "sky_color": "#123456",
        "ground_color": "#654321",
        "camera_mode": "first" if goal == "shooter" else "third",
        "goal": goal,
        "goal_text": "Цель от ИИ",
        "objects": objects,
    }


def test_textual_3d_chat_ai_builds_custom_scene_and_opens_browser(
    tmp_path: Path, monkeypatch
) -> None:
    from vortexcode.three_d import Scene
    from vortexcode.three_d import builder as builder_mod
    from vortexcode.three_d.manager import ThreeDGameManager

    games_root = tmp_path / "games3d"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(games_root))
    opened: list[tuple[str, str]] = []
    import vortexcode.desktop as desktop

    monkeypatch.setattr(ThreeDGameManager, "_server_ready", lambda self, port: False)
    monkeypatch.setattr(
        desktop,
        "open_with_default",
        lambda path: opened.append(("file", str(path))) or True,
    )
    calls: list[str] = []

    def fake_generate(prompt: str, **_kwargs):
        calls.append(prompt)
        return Scene.model_validate(_ai_scene_payload("unique_ai_object")), "ai"

    monkeypatch.setattr(builder_mod, "generate_scene_with_ai_detailed", fake_generate)
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            pages = app.query_one("#pages", ContentSwitcher)
            await pilot.press("ctrl+5")
            assert pages.current == "page-3d"
            switcher = app.query_one("#mode-switcher-3d", ContentSwitcher)
            assert switcher.current == "pane-3d-chat"

            composer = app.query_one("#game3d-chat-input", TextArea)
            composer.text = "Придумай космическую сцену с фиолетовым шаром"
            await pilot.click("#game3d-chat-send")
            await _wait_until_idle(app, pilot)

            assert calls and "фиолетовым" in calls[0]
            records = ThreeDGameManager(games_root).list_games()
            assert len(records) == 1
            slug = records[0]["slug"]
            game_dir = games_root / slug
            assert (game_dir / "index.html").is_file()
            data = __import__("json").loads(
                (game_dir / "game.json").read_text(encoding="utf-8")
            )
            assert data["scene"]["objects"][0]["id"] == "unique_ai_object"
            assert "template" not in data
            assert opened and opened[-1][0] == "file"
            assert slug in opened[-1][1]
            assert app._last_3d_game_slug == slug
            status = str(app.query_one("#game3d-chat-status", Static).render())
            assert slug in status

            count = len(opened)
            await pilot.click("#game3d-open-last")
            await pilot.pause(0.05)
            assert len(opened) == count + 1

    asyncio.run(exercise())


def test_textual_3d_chat_builds_cs_scene_and_opens_browser(
    tmp_path: Path, monkeypatch
) -> None:
    from vortexcode.three_d import Scene
    from vortexcode.three_d import builder as builder_mod
    from vortexcode.three_d.manager import ThreeDGameManager

    games_root = tmp_path / "games3d"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(games_root))
    opened: list[tuple[str, str]] = []
    import vortexcode.desktop as desktop

    monkeypatch.setattr(ThreeDGameManager, "_server_ready", lambda self, port: False)
    monkeypatch.setattr(
        desktop,
        "open_with_default",
        lambda path: opened.append(("file", str(path))) or True,
    )

    def fake_generate(prompt: str, **_kwargs):
        assert "cs 1.6" in prompt.lower()
        return Scene.model_validate(_ai_scene_payload("ai_cs_unique", goal="shooter")), "ai"

    monkeypatch.setattr(builder_mod, "generate_scene_with_ai_detailed", fake_generate)
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+5")
            composer = app.query_one("#game3d-chat-input", TextArea)
            composer.text = "напиши мне игру на подобие cs 1.6"
            await pilot.press("enter")
            await _wait_until_idle(app, pilot)

            assert app._last_3d_game_slug == "counter-strike-1-6"
            game_dir = games_root / "counter-strike-1-6"
            data = __import__("json").loads(
                (game_dir / "game.json").read_text(encoding="utf-8")
            )
            assert data["scene"]["goal"] == "shooter"
            assert any(obj.get("enemy") for obj in data["scene"]["objects"])
            assert data["scene"]["objects"][0]["id"] == "ai_cs_unique"
            assert opened and opened[-1][0] == "file"
            assert "counter-strike-1-6" in opened[-1][1]

    asyncio.run(exercise())


def test_textual_3d_chat_shows_fallback_generation(tmp_path: Path, monkeypatch) -> None:
    from vortexcode.three_d import fallback_scene_from_prompt
    from vortexcode.three_d import builder as builder_mod
    from vortexcode.three_d.manager import ThreeDGameManager

    games_root = tmp_path / "games3d"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(games_root))
    import vortexcode.desktop as desktop

    monkeypatch.setattr(ThreeDGameManager, "_server_ready", lambda self, port: False)
    monkeypatch.setattr(desktop, "open_with_default", lambda path: True)
    monkeypatch.setattr(
        builder_mod,
        "generate_scene_with_ai_detailed",
        lambda prompt, **_kwargs: (fallback_scene_from_prompt(prompt), "fallback"),
    )
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+5")
            composer = app.query_one("#game3d-chat-input", TextArea)
            composer.text = "Сделай 3D-паркур"
            await pilot.click("#game3d-chat-send")
            await _wait_until_idle(app, pilot)
            records = ThreeDGameManager(games_root).list_games()
            assert len(records) == 1
            assert records[0]["goal"] == "reach"
            saved = __import__("json").loads(
                (games_root / records[0]["slug"] / "game.json").read_text(encoding="utf-8")
            )
            assert "template" not in saved
            assert app._last_3d_game_slug == records[0]["slug"]

    asyncio.run(exercise())


def test_textual_3d_chat_local_commands_list_run_delete(
    tmp_path: Path, monkeypatch
) -> None:
    from vortexcode.three_d import builder as builder_mod
    from vortexcode.three_d.manager import ThreeDGameManager

    games_root = tmp_path / "games3d"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(games_root))
    opened: list[tuple[str, str]] = []
    import vortexcode.desktop as desktop

    monkeypatch.setattr(ThreeDGameManager, "_server_ready", lambda self, port: False)
    monkeypatch.setattr(
        desktop,
        "open_with_default",
        lambda path: opened.append(("file", str(path))) or True,
    )
    monkeypatch.setattr(
        builder_mod,
        "generate_scene_with_ai_detailed",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("AI should not be called")),
    )
    manager = ThreeDGameManager(games_root)
    manager.create_game(
        "Локальная игра",
        scene={
            "title": "Local",
            "goal": "showcase",
            "objects": [
                {
                    "id": "local_obj",
                    "kind": "box",
                    "position": [0, 1, 0],
                    "scale": [1, 2, 1],
                    "color": "#a6e3a1",
                    "solid": False,
                }
            ],
        },
    )
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+5")
            composer = app.query_one("#game3d-chat-input", TextArea)

            composer.text = "список игр"
            await pilot.click("#game3d-chat-send")
            assert not app._busy

            composer.text = "запусти lokalnaya-igra"
            await pilot.click("#game3d-chat-send")
            await pilot.pause(0.05)
            assert not app._busy

            composer.text = "запусти Локальная игра"
            await pilot.click("#game3d-chat-send")
            await pilot.pause(0.05)
            assert opened and opened[-1][0] == "file"
            assert "lokalnaya-igra" in opened[-1][1]

            composer.text = "удали Локальная игра"
            await pilot.click("#game3d-chat-send")
            await pilot.pause(0.1)
            assert ThreeDGameManager(games_root).list_games() == []

    asyncio.run(exercise())


def test_textual_main_chat_auto_creates_and_opens_3d_game(
    tmp_path: Path, monkeypatch
) -> None:
    from vortexcode.three_d.manager import ThreeDGameManager

    games_root = tmp_path / "games3d"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(games_root))
    opened: list[tuple[str, str]] = []
    import vortexcode.desktop as desktop

    monkeypatch.setattr(ThreeDGameManager, "_server_ready", lambda self, port: False)
    monkeypatch.setattr(
        desktop,
        "open_with_default",
        lambda path: opened.append(("file", str(path))) or True,
    )
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
        task_runner=lambda _prompt, _mode: "Готово.",
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            app._submit_prompt("Создай 3D-игру «Тест-Чат»")
            await _wait_until_idle(app, pilot)
            assert (games_root / "test-chat" / "index.html").is_file()
            saved = __import__("json").loads(
                (games_root / "test-chat" / "game.json").read_text(encoding="utf-8")
            )
            assert "template" not in saved
            assert opened and opened[-1][0] == "file"
            assert "test-chat" in opened[-1][1]

    asyncio.run(exercise())


def test_textual_3d_chat_generates_full_html_racing_game(
    tmp_path: Path, monkeypatch
) -> None:
    from vortexcode.three_d import builder as builder_mod
    from vortexcode.three_d.manager import ThreeDGameManager

    games_root = tmp_path / "games3d"
    monkeypatch.setenv("VORTEX_3D_GAMES_DIR", str(games_root))
    opened: list[tuple[str, str]] = []
    import vortexcode.desktop as desktop

    monkeypatch.setattr(ThreeDGameManager, "_server_ready", lambda self, port: False)
    monkeypatch.setattr(
        desktop,
        "open_with_default",
        lambda path: opened.append(("file", str(path))) or True,
    )
    html_game = (
        "<!DOCTYPE html><html lang='ru'><head><title>Турбо Гонки</title></head>"
        "<body><canvas id='track'></canvas><script>window.RACE = true;</script></body></html>"
    )
    calls: list[str] = []

    def fake_html(prompt: str, **_kwargs):
        calls.append(prompt)
        return html_game, "ai"

    monkeypatch.setattr(builder_mod, "generate_html_game_with_ai_detailed", fake_html)
    monkeypatch.setattr(
        builder_mod,
        "generate_scene_with_ai_detailed",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("scene path should not be used")),
    )
    app = VortexTextualApp(
        _runtime(tmp_path / "workspace"),
        workspace_dir=tmp_path / "workspace",
        model_center=_ModelCenter(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.press("ctrl+5")
            composer = app.query_one("#game3d-chat-input", TextArea)
            composer.text = "Сделай гоночную игру про машины: трасса, соперники, круги и таймер"
            await pilot.click("#game3d-chat-send")
            await _wait_until_idle(app, pilot)

            assert calls and "гоночную" in calls[0]
            records = ThreeDGameManager(games_root).list_games()
            assert len(records) == 1
            assert records[0]["format"] == "html"
            assert records[0]["slug"] == "turbo-gonki"
            saved_dir = games_root / "turbo-gonki"
            assert (saved_dir / "index.html").read_text(encoding="utf-8") == html_game
            assert opened and opened[-1][0] == "file"
            assert "turbo-gonki" in opened[-1][1]
            status = str(app.query_one("#game3d-chat-status", Static).render())
            assert "turbo-gonki" in status

    asyncio.run(exercise())
