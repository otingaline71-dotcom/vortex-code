"""Built-in Docker/Podman test gate for clean release verification."""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = ["DockerGateResult", "detect_container_engine", "run_docker_gate"]


def __getattr__(name: str) -> Any:
    # Keep imports lazy so `python -m vortexcode.release.docker_gate` does not
    # load the module twice (and does not emit runpy's double-import warning).
    if name in __all__:
        module = import_module(".docker_gate", __name__)
        return getattr(module, name)
    if name == "docker_gate":
        return import_module(".docker_gate", __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
