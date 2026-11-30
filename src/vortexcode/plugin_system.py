"""
Система пользовательских плагинов VortexCode (директория plugins/ в корне проекта).

Отделена от встроенных модульных плагинов (vortexcode/plugins/).
Ядро при старте сканирует plugins/*.py, импортирует каждый модуль,
ищет в нём переменную `plugin` (экземпляр VortexPlugin) и регистрирует
команды и хуки в общий реестр.

Особенности:
  * при конфликте имён — предупреждение в stderr, первый победил;
  * ошибки в плагине не роняют ядро — ловятся, логируются в stderr,
    работа продолжается;
  * хуки вызываются в правильных точках пайплайна (on_prompt, on_tool_call,
    on_file_write) и обёрнуты в try/except.
"""

from __future__ import annotations

import importlib.util
import sys
import traceback
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable

from vortexcode import REPO_ROOT

__all__ = [
    "VortexPlugin",
    "RootPluginManager",
    "get_root_plugin_manager",
    "get_plugin_workspace",
    "load_root_plugins",
]

_root_manager: "RootPluginManager | None" = None
_plugin_workspace: ContextVar[Path | None] = ContextVar("vortex_plugin_workspace", default=None)


def get_plugin_workspace() -> Path:
    """Каталог, относительно которого плагин создаёт проекты.

    При вызове из интерактивной оболочки это текущая папка вывода VortexEnv,
    при вызове из CLI — рабочий каталог процесса.
    """
    return _plugin_workspace.get() or Path.cwd()


def get_root_plugin_manager() -> "RootPluginManager":
    """Вернуть синглтон менеджера корневых плагинов."""
    global _root_manager
    if _root_manager is None:
        _root_manager = RootPluginManager()
    return _root_manager


def load_root_plugins(plugins_dir: Path | None = None) -> list[str]:
    """Загрузить плагины из директории plugins/ (по умолчанию корень проекта)."""
    return get_root_plugin_manager().scan_and_load(plugins_dir)


class VortexPlugin:
    """Базовый интерфейс плагина VortexCode.

    Атрибуты:
        name: уникальное имя плагина
        description: человекопонятное описание
        version: версия плагина
        enabled: включён ли плагин
        commands: команды CLI, например {"ev3.build": handler}
        hooks: хуки ядра, например {"on_prompt": callable}
    """

    name: str = "unnamed_plugin"
    description: str = ""
    version: str = "1.0.0"
    enabled: bool = True
    commands: dict[str, Callable] = {}
    hooks: dict[str, Callable] = {}

    def __init__(self, config: dict | None = None) -> None:
        self.config = dict(config or {})
        self.setup(self.config)

    def setup(self, config: dict) -> None:
        """Инициализация плагина. Переопределяется в subclass."""
        pass


class RootPluginManager:
    """Менеджер пользовательских плагинов из корневой директории plugins/."""

    def __init__(self) -> None:
        self._plugins: dict[str, VortexPlugin] = {}
        self._plugins_dir: Path | None = None
        self._loaded = False

    # ---------- сканирование / загрузка ----------

    def scan_and_load(self, plugins_dir: Path | None = None, *, force: bool = False) -> list[str]:
        """Сканирует plugins/*.py, импортирует модули, регистрирует плагины.

        Возвращает список имён загруженных плагинов.
        При конфликте имён — предупреждение в stderr, победил первый.
        Ошибки в плагине логируются в stderr, ядро продолжает работу.
        """
        if plugins_dir is None:
            plugins_dir = self._resolve_plugins_dir()
        self._plugins_dir = plugins_dir.resolve()

        if not force and self._loaded:
            return list(self._plugins.keys())

        if force:
            self._plugins.clear()
        self._loaded = True

        loaded: list[str] = []
        if not self._plugins_dir.is_dir():
            return loaded

        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))

        for module_file in sorted(self._plugins_dir.glob("*.py")):
            if module_file.name.startswith("_"):
                continue
            mod_name = f"vortex_root_plugin_{module_file.stem}"
            try:
                spec = importlib.util.spec_from_file_location(mod_name, module_file)
                if spec is None or spec.loader is None:
                    continue
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)  # type: ignore[union-attr]
            except Exception as exc:
                print(f"[vortex plugin] ошибка импорта {module_file.name}: {exc}", file=sys.stderr)
                traceback.print_exc(file=sys.stderr)
                continue

            plugin = getattr(module, "plugin", None)
            if plugin is None:
                continue
            if not isinstance(plugin, VortexPlugin):
                print(
                    f"[vortex plugin] {module_file.name}: переменная `plugin` не является VortexPlugin",
                    file=sys.stderr,
                )
                continue

            try:
                self.register(plugin)
                loaded.append(plugin.name)
            except Exception as exc:
                print(f"[vortex plugin] ошибка регистрации {plugin.name}: {exc}", file=sys.stderr)
                traceback.print_exc(file=sys.stderr)

        return loaded

    def _resolve_plugins_dir(self) -> Path:
        cwd_plugins = Path.cwd() / "plugins"
        if cwd_plugins.is_dir():
            return cwd_plugins
        return REPO_ROOT / "plugins"

    # ---------- регистрация ----------

    def register(self, plugin: VortexPlugin) -> None:
        if plugin.name in self._plugins:
            print(
                f"[vortex plugin] конфликт имён плагина '{plugin.name}': "
                "первый зарегистрированный плагин оставил команду, дубликат проигнорирован.",
                file=sys.stderr,
            )
            return
        self._plugins[plugin.name] = plugin

    # ---------- управление ----------

    def list_plugins(self) -> list[dict[str, Any]]:
        return [
            {
                "name": p.name,
                "description": p.description,
                "version": p.version,
                "enabled": p.enabled,
                "commands": sorted(p.commands.keys()),
                "hooks": sorted(p.hooks.keys()),
            }
            for p in self._plugins.values()
        ]

    def get(self, name: str) -> VortexPlugin | None:
        return self._plugins.get(name)

    def set_enabled(self, name: str, enabled: bool) -> bool:
        plugin = self._plugins.get(name)
        if plugin is None:
            return False
        plugin.enabled = bool(enabled)
        return True

    def reload(self, plugins_dir: Path | None = None) -> list[str]:
        return self.scan_and_load(plugins_dir, force=True)

    # ---------- команды ----------

    def resolve_command(self, cmd: str, args: list[str]) -> tuple[Callable | None, list[str]]:
        """Найти обработчик команды.

        Поддерживает точное совпадение `cmd` и точечное `cmd.args[0]`
        (например, cmd="ev3", args=["new","demo"] → команда "ev3.new",
        эффективные аргументы ["demo"]).
        """
        handler = self.get_command(cmd)
        if handler is not None:
            return handler, list(args)
        if args:
            dotted = f"{cmd}.{args[0]}"
            handler = self.get_command(dotted)
            if handler is not None:
                return handler, list(args[1:])
        return None, []

    def get_command(self, cmd: str) -> Callable | None:
        for plugin in self._plugins.values():
            if not plugin.enabled:
                continue
            handler = plugin.commands.get(cmd)
            if handler is not None:
                return handler
        return None

    def dispatch_command(
        self,
        cmd: str,
        args: list[str],
        workspace: Path | None = None,
    ) -> str | None:
        handler, eff_args = self.resolve_command(cmd, args)
        if handler is None:
            return None
        token = _plugin_workspace.set(Path(workspace).resolve() if workspace else None)
        try:
            return handler(eff_args)
        except SystemExit:
            raise
        except Exception as exc:
            print(f"[vortex plugin] команда '{cmd}' упала: {exc}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return f"[ошибка плагина] команда '{cmd}': {exc}"
        finally:
            _plugin_workspace.reset(token)

    # ---------- хуки ----------

    def get_hooks(self, hook_name: str) -> list[Callable]:
        hooks: list[Callable] = []
        for plugin in self._plugins.values():
            if not plugin.enabled:
                continue
            h = plugin.hooks.get(hook_name)
            if h is not None:
                hooks.append(h)
        return hooks

    def call_hook(self, hook_name: str, **kwargs: Any) -> Any:
        """Вызывает все хуки с именем hook_name. Исключения логятся в stderr.

        Для on_prompt: возвращает (возможно изменённые) messages;
        каждый следующий хук получает результат предыдущего.
        """
        result = None
        for hook in self.get_hooks(hook_name):
            try:
                out = hook(**kwargs)
                if out is not None:
                    result = out
            except SystemExit:
                raise
            except Exception as exc:
                print(f"[vortex plugin] хук '{hook_name}' плагина упал: {exc}", file=sys.stderr)
                traceback.print_exc(file=sys.stderr)
        return result
