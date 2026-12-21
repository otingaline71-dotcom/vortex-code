"""Service wrappers for the VortexCode launcher.

Each class owns exactly one runtime concern:
- ClientPortService: Client Port HTTP/WebSocket server + shared runtime state.
- ShellService: interactive TUI shell attached to an already running runtime.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import uvicorn

from vortexcode.bridge.client_port_server import create_app

from .options import LaunchOptions


class ServiceError(RuntimeError):
    """Raised when a launcher-managed service cannot start or stops unexpectedly."""


class ClientPortService:
    """Run the FastAPI/WebSocket Client Port in a background daemon thread."""

    name = "client-port"

    def __init__(self, options: LaunchOptions) -> None:
        self.options = options
        self.runtime: Any | None = None
        self._app: Any | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None

    @property
    def running(self) -> bool:
        return bool(
            self._thread
            and self._thread.is_alive()
            and self._server
            and getattr(self._server, "started", False)
        )

    def start(self, timeout: float = 15.0) -> Any:
        if self.running:
            return self.runtime

        self._error = None
        self._app = create_app(
            workspace_dir=self.options.workspace_dir,
            port=self.options.port,
        )
        config = uvicorn.Config(
            self._app,
            host=self.options.host,
            port=self.options.port,
            log_level="error",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._run_server,
            name="vortex-client-port",
            daemon=True,
        )
        self._thread.start()

        deadline = time.monotonic() + timeout
        while not getattr(self._server, "started", False):
            if not self._thread.is_alive():
                message = f"Client Port не запустился на {self.options.host}:{self.options.port}"
                if self._error is not None:
                    message = f"{message}: {self._error}"
                self.stop()
                raise ServiceError(message)
            if time.monotonic() >= deadline:
                self.stop()
                raise ServiceError(
                    f"Client Port не ответил за {timeout:.0f} с "
                    f"({self.options.host}:{self.options.port})"
                )
            time.sleep(0.05)

        self.runtime = getattr(self._app.state, "vortex", None)
        return self.runtime

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        self._close_runtime()
        self._server = None
        self._thread = None
        self._app = None
        self.runtime = None

    def _run_server(self) -> None:
        try:
            assert self._server is not None
            self._server.run()
        except BaseException as exc:
            self._error = exc

    def _close_runtime(self) -> None:
        runtime = self.runtime
        if runtime is None and self._app is not None:
            runtime = getattr(self._app.state, "vortex", None)
        if runtime is None:
            return
        env = getattr(runtime, "env", None)
        if env is not None:
            try:
                env.close()
            except Exception:
                pass


class ShellService:
    """Run the interactive terminal shell against an existing runtime."""

    name = "shell"

    def __init__(self, options: LaunchOptions) -> None:
        self.options = options

    def run(self, runtime: Any | None = None) -> None:
        import os
        import sys

        def run_legacy_shell() -> None:
            from vortexcode.run.run_shell import run_interactive_shell

            run_interactive_shell(
                workspace_dir=self.options.workspace_dir,
                port=self.options.port,
                initial_mode=str(getattr(runtime, "harness_mode", self.options.mode)),
                colab_url=self.options.colab_url,
                model_name=self.options.model_name,
                attachments=self.options.attachments,
                runtime=runtime,
            )

        legacy_requested = self.options.legacy_ui or os.environ.get(
            "VORTEX_LEGACY_TUI", ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        interactive_terminal = bool(
            getattr(sys.stdin, "isatty", lambda: False)()
            and getattr(sys.stdout, "isatty", lambda: False)()
        )
        if legacy_requested or not interactive_terminal or runtime is None:
            run_legacy_shell()
            return

        try:
            from vortexcode.run.textual_shell import VortexTextualApp
        except Exception as exc:
            print(
                f"[VortexCode] Textual UI недоступен ({exc}); запускаю классическую оболочку.",
                file=sys.stderr,
            )
            run_legacy_shell()
            return

        app = VortexTextualApp(
            runtime,
            workspace_dir=self.options.workspace_dir,
            port=self.options.port,
            initial_mode=self.options.mode,
        )
        result = app.run()
        if result == "legacy":
            run_legacy_shell()
