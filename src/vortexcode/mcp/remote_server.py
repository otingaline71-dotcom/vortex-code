"""Minimal MCP stdio server intended to be launched on the remote host over SSH.

Exposes a few safe remote diagnostics/read tools plus a guarded shell command so
VortexCode can operate through MCP over SSH.
"""

from __future__ import annotations

import json
import os
import platform
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

SERVER_INFO = {"name": "vortexcode-remote", "version": "1.0.0"}
PROTOCOL_VERSION = "2024-11-05"
MAX_OUTPUT = 12_000
DEFAULT_TIMEOUT = 25.0


def _workspace() -> Path:
    env = (os.environ.get("VORTEX_REMOTE_WORKSPACE") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    for name in ("vortexcode-prizes", "vortexcode-aaron"):
        candidate = Path.home() / name
        if candidate.is_dir():
            return candidate.resolve()
    return Path.cwd().resolve()


def _text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": str(text)[:MAX_OUTPUT]}], "isError": bool(is_error)}


def _service_state(name: str) -> str:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return (proc.stdout or proc.stderr or "unknown").strip()[:40]
    except Exception:
        return "unavailable"


def tool_remote_info(_arguments: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "hostname": socket.gethostname(),
        "user": os.environ.get("USER") or "",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cwd": str(Path.cwd()),
        "workspace": str(_workspace()),
    }
    return _text_result(json.dumps(payload, ensure_ascii=False, indent=2))


def tool_remote_project_status(arguments: dict[str, Any]) -> dict[str, Any]:
    workspace = _workspace()
    override = str(arguments.get("path") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_absolute() or ".." in candidate.parts:
            return _text_result("Разрешён только путь внутри рабочей папки.", is_error=True)
        workspace = (workspace / candidate).resolve()
        if workspace != _workspace() and _workspace() not in workspace.parents:
            return _text_result("Путь вне рабочей папки запрещён.", is_error=True)
    files = sorted(p.name for p in workspace.iterdir()) if workspace.is_dir() else []
    venv_python = workspace / ".venv" / "bin" / "python"
    payload = {
        "workspace": str(workspace),
        "exists": workspace.is_dir(),
        "entries": files[:60],
        "venv": venv_python.is_file(),
        "memory_dir": (workspace / ".vortex_memory").is_dir(),
        "services": {
            "vortexcode-prizes": _service_state("vortexcode-prizes.service"),
            "vortexcode-prizes-tunnel": _service_state("vortexcode-prizes-tunnel.service"),
        },
    }
    return _text_result(json.dumps(payload, ensure_ascii=False, indent=2))


def tool_remote_read_file(arguments: dict[str, Any]) -> dict[str, Any]:
    raw = str(arguments.get("path") or "").strip()
    if not raw:
        return _text_result("Нужен аргумент path.", is_error=True)
    workspace = _workspace()
    candidate = Path(raw).expanduser()
    if ".." in candidate.parts or candidate.is_absolute():
        return _text_result("Разрешены только относительные пути внутри рабочей папки.", is_error=True)
    target = (workspace / candidate).resolve()
    if workspace not in target.parents and target != workspace:
        return _text_result("Путь вне рабочей папки запрещён.", is_error=True)
    if not target.is_file():
        return _text_result("Файл не найден.", is_error=True)
    if target.stat().st_size > 512 * 1024:
        return _text_result("Файл больше 512 КБ; чтение ограничено.", is_error=True)
    try:
        limit = max(1, min(int(arguments.get("max_chars") or 8000), MAX_OUTPUT))
        text = target.read_text(encoding="utf-8", errors="replace")
        return _text_result(text[:limit])
    except OSError as exc:
        return _text_result(f"Ошибка чтения: {exc}", is_error=True)


def tool_remote_shell(arguments: dict[str, Any]) -> dict[str, Any]:
    command = str(arguments.get("command") or "").strip()
    if not command:
        return _text_result("Нужен аргумент command.", is_error=True)
    workspace = _workspace()
    if not workspace.is_dir():
        return _text_result("Рабочая папка удалённого проекта не найдена.", is_error=True)
    try:
        from vortexcode.security.guardrails import assess_command, security_guard_enabled

        if security_guard_enabled():
            decision = assess_command(command, workspace)
            if decision.blocked:
                return _text_result(f"SECURITY: действие заблокировано ({decision.risk}).", is_error=True)
            if decision.requires_confirmation:
                return _text_result(
                    f"SECURITY: действие требует подтверждения ({decision.risk}).", is_error=True
                )
    except ImportError:
        pass
    try:
        timeout = max(1.0, min(float(arguments.get("timeout") or DEFAULT_TIMEOUT), 60.0))
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _text_result(f"Команда не завершилась за {timeout:.0f} с.", is_error=True)
    except OSError as exc:
        return _text_result(f"Ошибка запуска команды: {exc}", is_error=True)
    chunks: list[str] = []
    if proc.stdout:
        chunks.append(proc.stdout.rstrip())
    if proc.stderr:
        chunks.append("[stderr]\n" + proc.stderr.rstrip())
    body = "\n".join(chunks) or "(пустой вывод)"
    return _text_result(f"$ {command}\n{body}\n[exit={proc.returncode}]", is_error=proc.returncode != 0)


TOOLS: list[dict[str, Any]] = [
    {
        "name": "remote_info",
        "description": "Сведения об удалённом сервере: хост, пользователь, ОС, Python, рабочая папка.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "remote_project_status",
        "description": "Статус удалённого проекта, venv, .vortex_memory и user-сервисов.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Относительный путь внутри проекта"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "remote_read_file",
        "description": "Прочитать текстовый файл внутри удалённой рабочей папки (до 512 КБ).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Относительный путь в проекте"},
                "max_chars": {"type": "number", "description": "Максимум символов (по умолчанию 8000)"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "remote_shell",
        "description": "Выполнить безопасную команду в удалённой рабочей папке через MCP/SSH (таймаут до 60 с).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Команда оболочки"},
                "timeout": {"type": "number", "description": "Таймаут в секундах"},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
]

_HANDLERS = {
    "remote_info": tool_remote_info,
    "remote_project_status": tool_remote_project_status,
    "remote_read_file": tool_remote_read_file,
    "remote_shell": tool_remote_shell,
}


def handle_request(message: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return None
    method = str(message.get("method") or "")
    req_id = message.get("id")
    is_notification = req_id is None
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        result: Any = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        name = str(params.get("name") or "")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        handler = _HANDLERS.get(name)
        if handler is None:
            result = _text_result(f"Неизвестный инструмент: {name}", is_error=True)
        else:
            try:
                result = handler(arguments)
            except Exception as exc:
                result = _text_result(f"Ошибка инструмента {name}: {exc}", is_error=True)
    else:
        if is_notification:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    if is_notification:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def serve() -> int:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        response = handle_request(message)
        if response is None:
            continue
        sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    return 0


def main() -> int:
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
