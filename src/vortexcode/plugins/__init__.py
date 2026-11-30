"""Modular plugin architecture for VortexCode (DeepSeek Harness pattern)."""

from vortexcode.plugins.base import (
    HarnessPluginConfig,
    HookRuleConfig,
    InheritancePluginConfig,
    MemoryPluginConfig,
    OrchestratorPluginConfig,
    PluginManager,
    PluginsSettings,
    ProjectSetupPluginConfig,
    RouterPluginConfig,
    VortexPlugin,
    WebReachPluginConfig,
    create_default_plugin_manager,
)

__all__ = [
    "HarnessPluginConfig",
    "HookRuleConfig",
    "InheritancePluginConfig",
    "MemoryPluginConfig",
    "OrchestratorPluginConfig",
    "PluginManager",
    "PluginsSettings",
    "ProjectSetupPluginConfig",
    "RouterPluginConfig",
    "VortexPlugin",
    "WebReachPluginConfig",
    "create_default_plugin_manager",
]
