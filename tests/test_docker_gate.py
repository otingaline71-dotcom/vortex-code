"""Tests for the built-in Docker/Podman clean-room test gate."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from vortexcode.release import docker_gate
from vortexcode.release.docker_gate import (
    DockerGateResult,
    detect_container_engine,
    run_docker_gate,
)


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    return workspace


def _engine(tmp_path: Path) -> str:
    path = tmp_path / "fake-engine"
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    return str(path)


def _log_dir(tmp_path: Path) -> tuple[Path, object]:
    logs = tmp_path / "gate-logs"

    def fake_mkdtemp(prefix: str = "") -> str:
        assert prefix == "vortex-docker-gate-"
        logs.mkdir(parents=True, exist_ok=True)
        return str(logs)

    return logs, fake_mkdtemp


def _fake_runner(
    *,
    build_rc: int = 0,
    run_rc: int = 0,
    timeout_stage: str | None = None,
    cleanup_rm_error: bool = False,
):
    calls: list[list[str]] = []

    def runner(command, **kwargs):
        cmd = [str(part) for part in command]
        calls.append(cmd)
        stdout = kwargs.get("stdout")
        stage = cmd[1] if len(cmd) > 1 else ""
        if stage == timeout_stage:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 1)
        if stage == "rm" and cleanup_rm_error:
            raise OSError("rm failed")
        if stage == "build":
            if hasattr(stdout, "write"):
                stdout.write("BUILD_OUTPUT\n")
            return SimpleNamespace(returncode=build_rc)
        if stage == "run":
            if hasattr(stdout, "write"):
                stdout.write("TEST_OUTPUT\n")
            return SimpleNamespace(returncode=run_rc)
        return SimpleNamespace(returncode=0)

    return runner, calls


def test_gate_success_builds_runs_in_container_and_cleans_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    logs, fake_mkdtemp = _log_dir(tmp_path)
    monkeypatch.setattr(docker_gate.tempfile, "mkdtemp", fake_mkdtemp)
    runner, calls = _fake_runner()

    result = run_docker_gate(
        workspace=ws,
        engine=_engine(tmp_path),
        image="vortexcode-test:unit",
        timeout=30,
        runner=runner,
    )

    assert isinstance(result, DockerGateResult)
    assert result.ok is True
    assert result.cleaned is True
    assert result.stage == "completed"
    assert result.returncode == 0
    assert result.engine == _engine(tmp_path)
    assert "BUILD_OUTPUT" in result.output and "TEST_OUTPUT" in result.output
    assert result.format_report().startswith("=== VortexCode Docker Test Gate: ✅ PASSED ===")
    assert not logs.exists(), "temporary gate logs must be removed"

    build_cmd, run_cmd = calls[0], calls[1]
    assert build_cmd[:2] == [_engine(tmp_path), "build"]
    assert build_cmd[3] == "vortexcode-test:unit"
    assert build_cmd[-1] == str(ws)
    assert run_cmd[:2] == [_engine(tmp_path), "run"]
    assert "--rm" in run_cmd
    assert "--tmpfs" in run_cmd
    assert any("/tmp:rw" in part for part in run_cmd)
    assert "PYTHONDONTWRITEBYTECODE=1" in run_cmd
    assert "PYTEST_ADDOPTS=-p no:cacheprovider -q" in run_cmd
    assert run_cmd[-3:] == ["python", "-m", "pytest"] or run_cmd[-4:] == ["python", "-m", "pytest", "-q"]
    assert "vortexcode-test:unit" in run_cmd

    cleanup = [cmd for cmd in calls[2:]]
    assert any(cmd[1] == "rm" and "-f" in cmd for cmd in cleanup)
    assert any(cmd[1] == "rmi" and "-f" in cmd for cmd in cleanup)


def test_gate_failure_still_cleans_container_logs_and_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    logs, fake_mkdtemp = _log_dir(tmp_path)
    monkeypatch.setattr(docker_gate.tempfile, "mkdtemp", fake_mkdtemp)
    runner, calls = _fake_runner(run_rc=1)

    result = run_docker_gate(workspace=ws, engine=_engine(tmp_path), timeout=10, runner=runner)

    assert result.ok is False
    assert result.cleaned is True
    assert result.stage == "test"
    assert result.returncode == 1
    assert "TEST_OUTPUT" in result.output
    assert not logs.exists()
    assert any(cmd[1] == "rm" for cmd in calls)
    assert any(cmd[1] == "rmi" for cmd in calls)
    assert result.format_report().startswith("=== VortexCode Docker Test Gate: ❌ FAILED ===")


def test_gate_build_failure_skips_container_run_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    logs, fake_mkdtemp = _log_dir(tmp_path)
    monkeypatch.setattr(docker_gate.tempfile, "mkdtemp", fake_mkdtemp)
    runner, calls = _fake_runner(build_rc=2)

    result = run_docker_gate(workspace=ws, engine=_engine(tmp_path), timeout=10, runner=runner)

    assert result.ok is False
    assert result.cleaned is True
    assert result.stage == "build"
    assert result.returncode == 2
    assert "BUILD_OUTPUT" in result.output
    assert not any(cmd[1] == "run" for cmd in calls)
    assert not logs.exists()
    assert any(cmd[1] == "rmi" for cmd in calls)


def test_gate_timeouts_are_reported_and_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    monkeypatch.setattr(docker_gate.tempfile, "mkdtemp", _log_dir(tmp_path)[1])
    runner, calls = _fake_runner(timeout_stage="run")
    result = run_docker_gate(workspace=ws, engine=_engine(tmp_path), timeout=5, runner=runner)
    assert result.ok is False
    assert result.cleaned is True
    assert result.stage == "test-timeout"
    assert result.returncode == 124
    assert any(cmd[1] == "rm" for cmd in calls)

    monkeypatch.setattr(docker_gate.tempfile, "mkdtemp", _log_dir(tmp_path)[1])
    build_runner, build_calls = _fake_runner(timeout_stage="build")
    build_result = run_docker_gate(workspace=ws, engine=_engine(tmp_path), timeout=5, runner=build_runner)
    assert build_result.stage == "build-timeout"
    assert build_result.returncode == 124
    assert build_result.cleaned is True
    assert not any(cmd[1] == "run" for cmd in build_calls)


def test_gate_keep_image_and_cleanup_error_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    logs, fake_mkdtemp = _log_dir(tmp_path)
    monkeypatch.setattr(docker_gate.tempfile, "mkdtemp", fake_mkdtemp)
    runner, calls = _fake_runner()
    result = run_docker_gate(
        workspace=ws,
        engine=_engine(tmp_path),
        keep_image=True,
        timeout=10,
        runner=runner,
    )
    assert result.ok is True and result.cleaned is True
    assert any(cmd[1] == "rm" for cmd in calls)
    assert not any(cmd[1] == "rmi" for cmd in calls)
    assert not logs.exists()

    logs2, fake_mkdtemp2 = _log_dir(tmp_path / "second")
    monkeypatch.setattr(docker_gate.tempfile, "mkdtemp", fake_mkdtemp2)
    broken_runner, _ = _fake_runner(cleanup_rm_error=True)
    broken = run_docker_gate(workspace=ws, engine=_engine(tmp_path), timeout=10, runner=broken_runner)
    assert broken.ok is True
    assert broken.cleaned is False
    assert "[cleanup]" in broken.output
    assert not logs2.exists()


def test_gate_requires_dockerfile_and_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner, calls = _fake_runner()
    empty = tmp_path / "empty"
    empty.mkdir()
    result = run_docker_gate(workspace=empty, engine=_engine(tmp_path), runner=runner)
    assert result.ok is False
    assert result.stage == "validate"
    assert result.returncode == 2
    assert calls == []

    monkeypatch.delenv("VORTEX_CONTAINER_ENGINE", raising=False)
    monkeypatch.setattr(docker_gate.shutil, "which", lambda name: None)
    no_engine = run_docker_gate(workspace=empty, runner=runner)
    assert no_engine.ok is False
    assert no_engine.engine == "none"
    assert no_engine.stage == "detect-engine"
    assert no_engine.returncode == 127
    assert calls == []


def test_detect_container_engine_prefers_docker_then_podman(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VORTEX_CONTAINER_ENGINE", raising=False)
    available = {"docker": "/usr/bin/docker", "podman": "/usr/bin/podman"}
    monkeypatch.setattr(docker_gate.shutil, "which", lambda name: available.get(name))
    assert detect_container_engine() == "/usr/bin/docker"

    available.pop("docker")
    assert detect_container_engine() == "/usr/bin/podman"

    explicit = tmp_path / "custom-engine"
    explicit.write_text("#!/bin/sh\n", encoding="utf-8")
    assert detect_container_engine(str(explicit)) == str(explicit)
    assert detect_container_engine(str(tmp_path / "missing-engine")) is None

    monkeypatch.setenv("VORTEX_CONTAINER_ENGINE", "podman")
    assert detect_container_engine() == "/usr/bin/podman"


def test_gate_cli_reports_missing_engine(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("VORTEX_CONTAINER_ENGINE", raising=False)
    rc = docker_gate.main(["--engine", "/definitely/missing/engine"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "Docker Test Gate: ❌ FAILED" in out
    assert "Не найден Docker или Podman" in out

    from vortexcode.launcher.cli import _BUILTIN_COMMANDS
    from vortexcode.launcher.parser import build_parser

    assert "docker-test" in _BUILTIN_COMMANDS
    assert build_parser().parse_args(["verify", "--docker"]).docker is True
    assert build_parser().parse_args(["docker-test"]).command == "docker-test"


def test_docker_gate_assets_are_present_and_hardened() -> None:
    from vortexcode import REPO_ROOT

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:" in dockerfile
    assert "pytest" in dockerfile
    assert "PYTHONDONTWRITEBYTECODE=1" in dockerfile
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "dockerfile: Dockerfile" in compose and "tmpfs:" in compose
    ignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    for entry in (".git", ".venv", ".vortex_memory", ".env", "trajectories"):
        assert entry in ignore
    script = REPO_ROOT / "scripts" / "docker_test.sh"
    assert script.is_file()
    mode = script.stat().st_mode
    assert mode & stat.S_IXUSR
    text = script.read_text(encoding="utf-8")
    assert "vortexcode.release.docker_gate" in text
    assert "PYTHONPATH" in text
