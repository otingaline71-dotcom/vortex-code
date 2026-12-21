from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.widgets import ContentSwitcher, DataTable, Input, Select, Static

from vortexcode.launcher.options import LaunchOptions
from vortexcode.launcher.parser import build_parser
from vortexcode.launcher.services import ShellService
from vortexcode.run.textual_shell import VortexTextualApp


class _Memory:
    def __init__(self) -> None:
        self.switched: list[str] = []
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
