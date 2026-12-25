"""MCP manager: connects configured servers over SSH/stdio and exposes tools."""

from __future__ import annotations

import threading
import time
from typing import Any

from vortexcode.security import redact_secrets

from .client import MCPClientError, MCPSession
from .config import load_server_configs


class MCPManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, MCPSession] = {}
        self._tools: dict[str, list[dict[str, Any]]] = {}
        self._status: dict[str, dict[str, Any]] = {}

    # ----------------------------------------------------------------- config
    def configs(self) -> dict[str, dict[str, Any]]:
        return load_server_configs()

    def _target_label(self, config: dict[str, Any]) -> str:
        transport = str(config.get("transport") or "stdio")
        if transport == "ssh":
            return str(config.get("ssh_host") or "")
        cmd = config.get("command")
        if isinstance(cmd, list):
            return " ".join(str(part) for part in cmd[:2])
        return str(cmd or "")

    def _status_entry(self, name: str, config: dict[str, Any]) -> dict[str, Any]:
        session = self._sessions.get(name)
        connected = bool(session and session.initialized)
        previous = self._status.get(name) or {}
        tools = self._tools.get(name) or []
        return {
            "name": name,
            "transport": str(config.get("transport") or "stdio"),
            "target": self._target_label(config),
            "enabled": bool(config.get("enabled", True)),
            "connected": connected,
            "tools_count": len(tools) if connected else int(previous.get("tools_count") or 0),
            "tools": [tool["name"] for tool in tools][:80] if connected else list(previous.get("tools") or []),
            "error": "" if connected else str(previous.get("error") or ""),
            "last_checked": previous.get("last_checked") or 0.0,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            configs = self.configs()
            servers = [self._status_entry(name, cfg) for name, cfg in configs.items()]
            tools: list[dict[str, Any]] = []
            for name in configs:
                if name in self._tools and self._sessions.get(name) and self._sessions[name].initialized:
                    tools.extend(self._tools[name])
            connected = sum(1 for row in servers if row["connected"])
            enabled = sum(1 for row in servers if row["enabled"])
            return {
                "configured": len(servers),
                "enabled": enabled,
                "connected": connected,
                "active": connected > 0,
                "servers": servers,
                "tools": tools,
            }

    # ---------------------------------------------------------------- connect
    def connect(self, name: str, *, raise_on_error: bool = True) -> dict[str, Any]:
        with self._lock:
            configs = self.configs()
            config = configs.get(name)
            if config is None:
                if raise_on_error:
                    raise MCPClientError(f"MCP-сервер не найден: {name}")
                return {"name": name, "connected": False, "error": "MCP-сервер не найден."}
            session = self._sessions.get(name)
            if session is not None and session.initialized:
                return self._status_entry(name, config)
            old = self._sessions.pop(name, None)
            if old is not None:
                old.close()
            session = MCPSession(config)
            try:
                init = session.initialize()
                raw_tools = session.list_tools()
                tools: list[dict[str, Any]] = []
                for item in raw_tools:
                    tool_name = str(item.get("name") or "").strip()
                    if not tool_name:
                        continue
                    tools.append(
                        {
                            "name": tool_name,
                            "full_name": f"{name}.{tool_name}",
                            "server": name,
                            "description": str(item.get("description") or "")[:500],
                            "input_schema": item.get("inputSchema") or item.get("input_schema") or {},
                        }
                    )
                self._sessions[name] = session
                self._tools[name] = tools
                self._status[name] = {
                    "connected": True,
                    "tools_count": len(tools),
                    "tools": [tool["name"] for tool in tools][:80],
                    "error": "",
                    "last_checked": time.time(),
                    "protocol": str(init.get("protocolVersion") or ""),
                }
                return self._status_entry(name, config)
            except Exception as exc:
                session.close()
                message = redact_secrets(str(exc))[:600]
                self._status[name] = {
                    "connected": False,
                    "tools_count": 0,
                    "tools": [],
                    "error": message,
                    "last_checked": time.time(),
                }
                if raise_on_error:
                    raise MCPClientError(message) from exc
                return self._status_entry(name, config)

    def disconnect(self, name: str | None = None) -> None:
        with self._lock:
            if name is None:
                names = list(self._sessions)
            else:
                names = [name]
            for item in names:
                session = self._sessions.pop(item, None)
                if session is not None:
                    session.close()
                self._tools.pop(item, None)
                if item in self._status:
                    self._status[item]["connected"] = False
                    self._status[item]["tools_count"] = 0
                    self._status[item]["tools"] = []

    def activate_configured(self) -> dict[str, Any]:
        with self._lock:
            configs = self.configs()
        errors: list[str] = []
        connected = 0
        enabled = 0
        for name, config in configs.items():
            if not config.get("enabled", True):
                continue
            enabled += 1
            row = self.connect(name, raise_on_error=False)
            if row.get("connected"):
                connected += 1
            elif row.get("error"):
                errors.append(f"{name}: {row['error']}")
        status = self.status()
        status.update(
            {
                "ok": bool(enabled == 0 or connected > 0),
                "errors": errors,
                "activated_at": time.time(),
            }
        )
        return status

    # ------------------------------------------------------------------ tools
    def list_tools(self, *, connect: bool = False) -> list[dict[str, Any]]:
        if connect:
            self.activate_configured()
        with self._lock:
            configs = self.configs()
            rows: list[dict[str, Any]] = []
            for name in configs:
                session = self._sessions.get(name)
                if session is None or not session.initialized:
                    continue
                rows.extend(self._tools.get(name) or [])
            return rows

    def _split_tool_name(self, full_name: str) -> tuple[str, str]:
        raw = (full_name or "").strip()
        if "." in raw:
            server, tool = raw.split(".", 1)
            return server, tool
        if "__" in raw:
            server, tool = raw.split("__", 1)
            return server, tool
        known = self.list_tools(connect=False)
        for item in known:
            if item.get("name") == raw or item.get("full_name") == raw:
                return str(item["server"]), str(item["name"])
        raise MCPClientError(f"Неверное имя MCP-инструмента: {raw}. Формат: <сервер>.<инструмент>")

    def call_tool(self, full_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        server, tool = self._split_tool_name(full_name)
        with self._lock:
            configs = self.configs()
            if server not in configs:
                raise MCPClientError(f"MCP-сервер не найден: {server}")
            session = self._sessions.get(server)
            if session is None or not session.initialized:
                with self._lock:
                    row = self.connect(server, raise_on_error=False)
                if not row.get("connected"):
                    raise MCPClientError(str(row.get("error") or f"MCP-сервер {server} недоступен."))
                session = self._sessions.get(server)
            if session is None or not session.initialized:
                raise MCPClientError(f"MCP-сервер {server} недоступен.")
        result = session.call_tool(tool, arguments or {})
        parts: list[str] = []
        for item in result.get("content") or []:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                elif item.get("type") == "resource":
                    resource = item.get("resource") or {}
                    if isinstance(resource, dict) and resource.get("text"):
                        parts.append(str(resource.get("text")))
            elif isinstance(item, str):
                parts.append(item)
        text = "\n".join(part for part in parts if part).strip()
        if not text:
            structured = result.get("structuredContent")
            if structured is not None:
                text = str(structured)
        return {
            "ok": not bool(result.get("isError")),
            "server": server,
            "tool": tool,
            "content": redact_secrets(text)[:100_000],
            "raw": result,
        }

    def prompt_summary(self) -> str:
        try:
            status = self.status()
        except Exception as exc:
            return f"MCP: ошибка чтения конфигурации ({redact_secrets(str(exc))[:120]})."
        if not status.get("configured"):
            return "MCP-серверы не настроены."
        lines = [
            f"MCP-серверы: настроено {status['configured']}, подключено {status['connected']}."
        ]
        for row in status["servers"]:
            state = "подключён" if row["connected"] else (row.get("error") or "не подключён")
            lines.append(
                f"- {row['name']} ({row['transport']} → {row['target'] or '—'}): {state}"
                + (f", инструментов: {row['tools_count']}" if row["connected"] else "")
            )
        tools = status.get("tools") or []
        if tools:
            lines.append("Доступные MCP-инструменты: " + ", ".join(str(t["full_name"]) for t in tools[:40]))
        lines.append(
            "Если MCP-сервер ещё не подключён — вызови `mcp_connect`, затем используй "
            "`mcp_call \"<сервер>.<инструмент>\" '{...}'`."
        )
        return "\n".join(lines)


_MCP_MANAGER: MCPManager | None = None
_MCP_LOCK = threading.Lock()


def get_mcp_manager() -> MCPManager:
    global _MCP_MANAGER
    with _MCP_LOCK:
        if _MCP_MANAGER is None:
            _MCP_MANAGER = MCPManager()
        return _MCP_MANAGER


def reset_mcp_manager_for_tests() -> None:
    global _MCP_MANAGER
    with _MCP_LOCK:
        if _MCP_MANAGER is not None:
            _MCP_MANAGER.disconnect()
        _MCP_MANAGER = None
