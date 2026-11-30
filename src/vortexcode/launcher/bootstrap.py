"""Launcher orchestration: wire independent services into one running app."""

from __future__ import annotations

from .options import LaunchOptions
from .services import ClientPortService, ShellService


class ServiceLauncher:
    """Start the full VortexCode service without putting logic in the entrypoint."""

    def __init__(self, options: LaunchOptions | None = None) -> None:
        self.options = options or LaunchOptions()
        self.client_port = ClientPortService(self.options)
        self.shell = ShellService(self.options)
        self.services = (self.client_port, self.shell)

    def run_full_service(self) -> None:
        runtime = self.client_port.start()
        try:
            self.shell.run(runtime)
        finally:
            self.client_port.stop()

    def run_server_only(self) -> None:
        from vortexcode.bridge.client_port_server import run_server

        run_server(
            host=self.options.host,
            port=self.options.port,
            workspace_dir=self.options.workspace_dir,
        )

    def run(self) -> None:
        self.run_full_service()


def run_full_service(options: LaunchOptions | None = None) -> None:
    ServiceLauncher(options).run_full_service()
