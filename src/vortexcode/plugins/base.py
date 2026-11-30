"""
Modular Plugin System & Lifecycle Hooks for VortexCode.

Inspired by DeepSeek Harness ("everything is a plugin" + config-driven lifecycle hooks).
Allows enabling/disabling subsystems via YAML config, `.vortex_project.yaml`, CLI, or Web UI.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from vortexcode.agent.hooks.abstract import AbstractAgentHook


class HarnessPluginConfig(BaseModel):
    enabled: bool = True
    isolation_mode: Literal["git_worktree", "snapshot", "none"] = "snapshot"
    auto_lint: bool = True
    auto_test: bool = True
    max_repair_attempts: int = 3
    rollback_on_failure: bool = True
    lint_commands: list[str] = Field(default_factory=list)
    test_commands: list[str] = Field(default_factory=list)
    trace_dir: str = ".vortex_verify"
    model_config = ConfigDict(extra="ignore")


class RouterPluginConfig(BaseModel):
    enabled: bool = True
    strategy: Literal["priority", "latency_weighted", "least_used", "round_robin"] = "priority"
    auto_refresh_catalog: bool = False
    refresh_ttl_seconds: int = 3600
    circuit_breaker_threshold: int = 3
    expose_openai_proxy: bool = True
    model_config = ConfigDict(extra="ignore")


class MemoryPluginConfig(BaseModel):
    enabled: bool = True
    sqlite_fts: bool = True
    auto_compress: bool = True
    compress_after_turns: int = 8
    track_file_graph: bool = True
    redact_private: bool = True
    model_config = ConfigDict(extra="ignore")


class WebReachPluginConfig(BaseModel):
    enabled: bool = True
    use_jina_reader: bool = True
    use_github_api: bool = True
    use_ddg_search: bool = True
    timeout_seconds: int = 12
    max_markdown_chars: int = 12000
    model_config = ConfigDict(extra="ignore")


class OrchestratorPluginConfig(BaseModel):
    enabled: bool = True
    enabled_roles: list[str] = Field(
        default_factory=lambda: ["architect", "reviewer", "debugger", "tester", "security"]
    )
    default_pipeline: str = "feature"
    max_subagent_steps: int = 10
    model_config = ConfigDict(extra="ignore")


class ProjectSetupPluginConfig(BaseModel):
    enabled: bool = True
    auto_load_project_rules: bool = True
    rules_file: str = ".vortex_memory/PROJECT_RULES.md"
    project_config_file: str = ".vortex_project.yaml"
    model_config = ConfigDict(extra="ignore")


class InheritancePluginConfig(BaseModel):
    enabled: bool = True
    auto_inherit_on_write: bool = True
    preserve_base_classes: bool = True
    auto_self_repair: bool = True
    max_self_repair_rounds: int = 3
    save_lineage_snapshots: bool = True
    model_config = ConfigDict(extra="ignore")


class HookRuleConfig(BaseModel):
    event: Literal["pre_tool", "post_tool", "pre_step", "post_verify"] = "pre_tool"
    pattern: str = ".*"
    action: Literal["block", "warn", "shell", "log"] = "log"
    command: str = ""
    message: str = ""
    enabled: bool = True
    model_config = ConfigDict(extra="ignore")


def _deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_dicts(merged[k], v)
        else:
            merged[k] = v
    return merged


class PluginsSettings(BaseModel):
    """Top-level configuration container for all modular VortexCode plugins."""

    execution_harness: HarnessPluginConfig = Field(default_factory=HarnessPluginConfig)
    llm_router: RouterPluginConfig = Field(default_factory=RouterPluginConfig)
    persistent_memory: MemoryPluginConfig = Field(default_factory=MemoryPluginConfig)
    web_reach: WebReachPluginConfig = Field(default_factory=WebReachPluginConfig)
    subagents: OrchestratorPluginConfig = Field(default_factory=OrchestratorPluginConfig)
    project_autoconfig: ProjectSetupPluginConfig = Field(default_factory=ProjectSetupPluginConfig)
    code_inheritance: InheritancePluginConfig = Field(default_factory=InheritancePluginConfig)
    hooks: list[HookRuleConfig] = Field(default_factory=list)
    model_config = ConfigDict(extra="ignore")

    @classmethod
    def load_for_workspace(
        cls,
        workspace_dir: Path,
        base: PluginsSettings | None = None,
    ) -> PluginsSettings:
        """Load `.vortex_project.yaml` overrides from workspace and merge onto `base`."""
        base_obj = base or cls()
        project_cfg_name = base_obj.project_autoconfig.project_config_file or ".vortex_project.yaml"
        cfg_path = Path(workspace_dir).resolve() / project_cfg_name
        if not cfg_path.exists() or not cfg_path.is_file():
            return base_obj.model_copy(deep=True)
        try:
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                return base_obj.model_copy(deep=True)
            plugins_override = raw.get("plugins")
            if not isinstance(plugins_override, dict):
                return base_obj.model_copy(deep=True)
            merged = _deep_merge_dicts(base_obj.model_dump(), plugins_override)
            return cls.model_validate(merged)
        except Exception:
            return base_obj.model_copy(deep=True)


CommandCallback = Callable[[list[str], str, Any], str]


class VortexPlugin:
    """Base interface for modular VortexCode plugins."""

    name: str = "base"
    title: str = "Base Plugin"
    version: str = "1.0.0"
    source_reference: str = "VortexCode"
    description: str = ""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = bool(enabled)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def get_commands(self) -> dict[str, CommandCallback]:
        return {}

    def get_hooks(self, env: Any) -> list[AbstractAgentHook]:
        return []

    def get_status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "version": self.version,
            "source_reference": self.source_reference,
            "description": self.description,
            "enabled": self.enabled,
            "commands": sorted(self.get_commands().keys()),
        }


class PluginManager:
    """Registry, command dispatcher, and pre/post tool hook runner."""

    def __init__(self, settings: PluginsSettings | None = None) -> None:
        self.settings = settings or PluginsSettings()
        self._plugins: dict[str, VortexPlugin] = {}
        self._command_index: dict[str, VortexPlugin] = {}
        self._hook_warnings: list[str] = []
        self._manual_overrides: dict[str, bool] = {}

    def register(self, plugin: VortexPlugin) -> None:
        self._plugins[plugin.name] = plugin
        for cmd_name in plugin.get_commands():
            self._command_index[cmd_name] = plugin

    def get(self, name: str) -> VortexPlugin | None:
        return self._plugins.get(name)

    def set_enabled(self, name: str, enabled: bool, *, record_override: bool = True) -> bool:
        plugin = self._plugins.get(name)
        if plugin is None:
            return False
        plugin.set_enabled(enabled)
        if record_override:
            self._manual_overrides[name] = bool(enabled)
        cfg_section = getattr(self.settings, name, None)
        if cfg_section is not None and hasattr(cfg_section, "enabled"):
            cfg_section.enabled = bool(enabled)
        return True

    def list_plugins(self) -> list[dict[str, Any]]:
        return [p.get_status() for p in self._plugins.values()]

    def has_command(self, cmd: str) -> bool:
        return cmd in self._command_index

    def dispatch_command(self, cmd: str, args: list[str], raw_action: str, env: Any) -> str | None:
        plugin = self._command_index.get(cmd)
        if plugin is None:
            return None
        if not plugin.enabled:
            return (
                f"[Plugin '{plugin.name}' disabled in config] "
                f"Включите плагин `{plugin.name}` в конфиге или через `/plugin {plugin.name} on`."
            )
        handlers = plugin.get_commands()
        handler = handlers.get(cmd)
        if handler is None:
            return None
        return handler(args, raw_action, env)

    def collect_agent_hooks(self, env: Any) -> list[AbstractAgentHook]:
        hooks: list[AbstractAgentHook] = []
        for plugin in self._plugins.values():
            if not plugin.enabled:
                continue
            hooks.extend(plugin.get_hooks(env))
        return hooks

    def run_pre_tool_hooks(self, cmd: str, raw_action: str, env: Any) -> tuple[bool, str]:
        """Run built-in sink safety gate and user-defined `pre_tool` rules."""
        from vortexcode.harness.isolation import check_command_sink_safety

        if getattr(self.settings.execution_harness, "enabled", True):
            safe, reason = check_command_sink_safety(raw_action)
            if not safe:
                return False, reason

        warnings: list[str] = []
        for rule in self.settings.hooks:
            if not rule.enabled or rule.event != "pre_tool":
                continue
            try:
                if not re.search(rule.pattern, raw_action, re.IGNORECASE):
                    continue
            except re.error:
                continue

            if rule.action == "block":
                msg = rule.message or f"Blocked by pre_tool hook rule ({rule.pattern})"
                return False, msg
            if rule.action == "warn":
                warnings.append(rule.message or f"Hook warning ({rule.pattern})")
            elif rule.action == "shell" and rule.command.strip():
                ok, out = self._exec_hook_shell(
                    rule.command,
                    payload={"event": "pre_tool", "command": cmd, "action": raw_action},
                    cwd=getattr(env, "cwd", Path.cwd()),
                )
                if not ok:
                    return False, rule.message or out or f"Blocked by pre_tool hook `{rule.command}`"
            elif rule.action == "log":
                self._record_hook_trace(env, "pre_tool", raw_action, rule.message or "matched")

        self._hook_warnings = warnings
        return True, ("; ".join(warnings) if warnings else "")

    def run_post_tool_hooks(self, cmd: str, raw_action: str, observation: str, env: Any) -> None:
        for rule in self.settings.hooks:
            if not rule.enabled or rule.event != "post_tool":
                continue
            try:
                if not re.search(rule.pattern, raw_action, re.IGNORECASE):
                    continue
            except re.error:
                continue

            if rule.action == "shell" and rule.command.strip():
                self._exec_hook_shell(
                    rule.command,
                    payload={
                        "event": "post_tool",
                        "command": cmd,
                        "action": raw_action,
                        "observation": observation[:1500],
                    },
                    cwd=getattr(env, "cwd", Path.cwd()),
                )
            elif rule.action == "log":
                self._record_hook_trace(env, "post_tool", raw_action, rule.message or "executed")

    @staticmethod
    def _exec_hook_shell(command: str, payload: dict[str, Any], cwd: Path) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                command,
                input=json.dumps(payload, ensure_ascii=False),
                cwd=str(cwd),
                shell=True,
                capture_output=True,
                text=True,
                timeout=10,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "VORTEX_HOOK_EVENT": str(payload.get("event", ""))},
            )
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            return proc.returncode == 0, out[:600]
        except Exception as exc:
            return False, str(exc)

    @staticmethod
    def _record_hook_trace(env: Any, event_name: str, raw_action: str, detail: str) -> None:
        tracer = getattr(env, "tracer", None)
        if tracer is not None:
            try:
                tracer.record(
                    run_id=getattr(env, "active_run_id", "aci") or "aci",
                    phase="hook",
                    command=raw_action.splitlines()[0][:160],
                    status="ok",
                    detail=f"{event_name}: {detail}",
                )
            except Exception:
                pass


def create_default_plugin_manager(
    env: Any = None,
    settings: PluginsSettings | None = None,
) -> PluginManager:
    """Create a PluginManager pre-populated with all modular VortexCode plugins."""
    cfg = settings or PluginsSettings()
    manager = PluginManager(settings=cfg)

    from vortexcode.agent.orchestrator import SubagentsPlugin
    from vortexcode.bridge.proxy_gateway import LLMRouterPlugin
    from vortexcode.harness.inheritance import CodeInheritancePlugin
    from vortexcode.harness.verifier import ExecutionHarnessPlugin
    from vortexcode.memory.persistent_store import PersistentMemoryPlugin
    from vortexcode.plugins.project_setup import ProjectSetupPlugin
    from vortexcode.plugins.web_reach import WebReachPlugin

    manager.register(ExecutionHarnessPlugin(cfg.execution_harness))
    manager.register(CodeInheritancePlugin(cfg.code_inheritance))
    manager.register(LLMRouterPlugin(cfg.llm_router))
    manager.register(PersistentMemoryPlugin(cfg.persistent_memory))
    manager.register(WebReachPlugin(cfg.web_reach))
    manager.register(SubagentsPlugin(cfg.subagents))
    manager.register(ProjectSetupPlugin(cfg.project_autoconfig))
    return manager
