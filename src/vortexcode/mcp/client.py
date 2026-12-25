"""Line-delimited JSON-RPC 2.0 MCP client supporting stdio and SSH transports."""

from __future__ import annotations

import json
import os
import queue
import shlex
import subprocess
import threading
import time
from collections import deque
from typing import Any

from vortexcode.security import redact_secrets

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "vortexcode-mcp", "version": "1.0.0"}


class MCPClientError(RuntimeError):
    """Raised when an MCP server/transport fails."""


class MCPSession:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = dict(config or {})
        self.name = str(self.config.get("name") or "mcp")
        self.transport = str(self.config.get("transport") or "stdio").lower()
        self.timeout = float(self.config.get("timeout") or 25.0)
        self.proc: subprocess.Popen[str] | None = None
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=30)
        self._write_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._next_id = 0
        self._initialized = False
        self._threads: list[threading.Thread] = []

    # ------------------------------------------------------------------ build
    def _build_command(self) -> tuple[list[str], dict[str, str] | None, str | None]:
        if self.transport == "ssh":
            host = str(self.config.get("ssh_host") or "").strip()
            if not host:
                raise MCPClientError("В SSH MCP-сервере не указан ssh_host.")
            ssh_bin = str(self.config.get("ssh_binary") or "ssh")
            cmd: list[str] = [ssh_bin, "-T"]
            options = [str(item) for item in (self.config.get("ssh_options") or [])]
            joined = " ".join(options).lower()
            if "batchmode" not in joined:
                cmd.extend(["-o", "BatchMode=yes"])
            if "connecttimeout" not in joined:
                cmd.extend(["-o", "ConnectTimeout=10"])
            if "stricthostkeychecking" not in joined:
                cmd.extend(["-o", "StrictHostKeyChecking=accept-new"])
            identity = str(self.config.get("identity_file") or "").strip()
            if identity:
                cmd.extend(["-i", os.path.expanduser(identity)])
            port = self.config.get("ssh_port")
            if port:
                cmd.extend(["-p", str(port)])
            cmd.extend(options)
            cmd.append(host)
            remote = str(self.config.get("remote_command") or "").strip()
            if not remote:
                remote = "python3 -m vortexcode.mcp.remote_server"
            cmd.append(remote)
            return cmd, None, None

        if self.transport == "stdio":
            raw_cmd = self.config.get("command")
            if isinstance(raw_cmd, str):
                cmd = shlex.split(raw_cmd)
            elif isinstance(raw_cmd, list):
                cmd = [str(part) for part in raw_cmd]
            else:
                cmd = []
            cmd.extend(str(arg) for arg in (self.config.get("args") or []))
            if not cmd:
                raise MCPClientError("В stdio MCP-сервере не указана команда.")
            env = os.environ.copy()
            for key, value in (self.config.get("env") or {}).items():
                env[str(key)] = str(value)
            cwd = self.config.get("cwd")
            return cmd, env, os.path.expanduser(str(cwd)) if cwd else None

        raise MCPClientError(f"Неподдерживаемый транспорт MCP: {self.transport}")

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self.alive:
            return
        cmd, env, cwd = self._build_command()
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=cwd,
            )
        except OSError as exc:
            raise MCPClientError(f"Не удалось запустить MCP-транспорт {self.name}: {exc}") from exc
        self._queue = queue.Queue()
        self._stderr.clear()
        stdout_thread = threading.Thread(target=self._read_stdout, name=f"mcp-out-{self.name}", daemon=True)
        stderr_thread = threading.Thread(target=self._read_stderr, name=f"mcp-err-{self.name}", daemon=True)
        stdout_thread.start()
        stderr_thread.start()
        self._threads = [stdout_thread, stderr_thread]

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def initialized(self) -> bool:
        return self._initialized and self.alive

    def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                self._queue.put(line)
        except Exception:
            pass
        finally:
            self._queue.put(None)

    def _read_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                clean = redact_secrets(line.rstrip())[:300]
                if clean:
                    self._stderr.append(clean)
        except Exception:
            pass

    def _stderr_tail(self) -> str:
        tail = " | ".join(list(self._stderr)[-4:])
        return redact_secrets(tail)[:500]

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        self._initialized = False
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        for thread in self._threads:
            thread.join(timeout=0.5)
        self._threads = []

    # ---------------------------------------------------------------- protocol
    def _send(self, payload: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or not self.alive:
            raise MCPClientError(
                f"MCP-процесс {self.name} не запущен"
                + (f": {self._stderr_tail()}" if self._stderr else "")
            )
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise MCPClientError(f"Канал MCP {self.name} закрыт: {exc}") from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        wait = float(timeout or self.timeout)
        with self._request_lock:
            self._next_id += 1
            req_id = self._next_id
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            self._send(payload)
            deadline = time.monotonic() + wait
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close()
                    raise MCPClientError(f"MCP-сервер {self.name} не ответил на {method} за {wait:.0f} с.")
                try:
                    line = self._queue.get(timeout=remaining)
                except queue.Empty:
                    self.close()
                    raise MCPClientError(f"MCP-сервер {self.name} не ответил на {method} за {wait:.0f} с.")
                if line is None:
                    tail = self._stderr_tail()
                    self.close()
                    raise MCPClientError(
                        f"MCP-соединение {self.name} закрыто" + (f": {tail}" if tail else ".")
                    )
                raw = line.strip()
                if not raw:
                    continue
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("id") != req_id:
                    continue
                if "error" in message and message["error"]:
                    error = message["error"]
                    if isinstance(error, dict):
                        text = str(error.get("message") or error)
                    else:
                        text = str(error)
                    raise MCPClientError(redact_secrets(text)[:600])
                return message.get("result")

    def initialize(self) -> dict[str, Any]:
        if self.initialized:
            return {"ok": True, "protocolVersion": PROTOCOL_VERSION}
        self.start()
        result = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        if not isinstance(result, dict):
            self.close()
            raise MCPClientError(f"MCP-сервер {self.name} вернул некорректный initialize.")
        self.notify("notifications/initialized")
        self._initialized = True
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        if not self.initialized:
            self.initialize()
        result = self.request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        return [item for item in (tools or []) if isinstance(item, dict) and item.get("name")]

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.initialized:
            self.initialize()
        result = self.request("tools/call", {"name": tool_name, "arguments": arguments or {}})
        return result if isinstance(result, dict) else {"content": [], "isError": False}
