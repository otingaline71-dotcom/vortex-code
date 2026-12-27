"""Built-in clean-room Docker/Podman test gate.

Builds the project image, runs the complete test suite inside an isolated
container with a tmpfs ``/tmp``, captures diagnostics to a temporary directory,
and removes the container, target image and temporary logs afterwards.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from vortexcode import REPO_ROOT

DEFAULT_IMAGE = "vortexcode-test:local"


@dataclass
class DockerGateResult:
    ok: bool
    engine: str
    image: str
    returncode: int
    output: str
    cleaned: bool = True
    stage: str = "completed"
    duration_seconds: float = 0.0

    def format_report(self) -> str:
        status = "✅ PASSED" if self.ok else "❌ FAILED"
        lines = [
            f"=== VortexCode Docker Test Gate: {status} ===",
            f"Engine  : {self.engine}",
            f"Image   : {self.image}",
            f"Stage   : {self.stage}",
            f"Exit    : {self.returncode}",
            f"Duration: {self.duration_seconds:.1f}s",
            f"Cleanup : {'complete (container/tmp logs/image removed)' if self.cleaned else 'INCOMPLETE'}",
            "",
            self.output.strip(),
        ]
        return "\n".join(lines).strip() + "\n"


def detect_container_engine(preferred: str | None = None) -> str | None:
    """Find docker first, otherwise rootless podman (or explicit env override)."""
    explicit = (preferred or os.environ.get("VORTEX_CONTAINER_ENGINE") or "").strip()
    if explicit:
        found = shutil.which(explicit)
        if found:
            return found
        if Path(explicit).is_file():
            return explicit
        return None
    for name in ("docker", "podman"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _tail(text: str, limit: int = 12000) -> str:
    if len(text) <= limit:
        return text
    return "… (начало вывода обрезано)\n" + text[-limit:]


def _run_logged(
    runner: Callable[..., Any],
    command: Sequence[str],
    *,
    timeout: float,
    log_dir: Path,
    log_name: str,
) -> tuple[int, str, bool]:
    """Run command capturing output into a temp log; return rc, text, timed_out."""
    log_path = log_dir / f"{log_name}.log"
    timed_out = False
    with open(log_path, "w", encoding="utf-8") as log_file:
        try:
            proc = runner(
                list(command),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=False,
            )
            returncode = int(getattr(proc, "returncode", 1))
        except subprocess.TimeoutExpired:
            returncode = 124
            timed_out = True
            try:
                log_file.write(f"\n[TIMEOUT after {timeout:.0f}s]\n")
            except OSError:
                pass
        except OSError as exc:
            returncode = 127
            try:
                log_file.write(f"\n[OSError: {exc}]\n")
            except OSError:
                pass
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    return returncode, text, timed_out


def run_docker_gate(
    *,
    workspace: str | Path | None = None,
    engine: str | None = None,
    image: str = DEFAULT_IMAGE,
    test_cmd: Sequence[str] | None = None,
    keep_image: bool = False,
    timeout: float = 900.0,
    runner: Callable[..., Any] | None = None,
) -> DockerGateResult:
    """Build and test in a clean container, removing all temporary artifacts."""
    workspace_path = Path(workspace or REPO_ROOT).expanduser().resolve()
    resolved_engine = detect_container_engine(engine)
    started = time.monotonic()
    if not resolved_engine:
        return DockerGateResult(
            ok=False,
            engine="none",
            image=image,
            returncode=127,
            output=(
                "Не найден Docker или Podman. Установите docker/podman или задайте "
                "VORTEX_CONTAINER_ENGINE=/path/to/engine."
            ),
            cleaned=True,
            stage="detect-engine",
            duration_seconds=time.monotonic() - started,
        )
    if not (workspace_path / "Dockerfile").is_file():
        return DockerGateResult(
            ok=False,
            engine=resolved_engine,
            image=image,
            returncode=2,
            output=f"Dockerfile не найден в {workspace_path}",
            cleaned=True,
            stage="validate",
            duration_seconds=time.monotonic() - started,
        )

    run = runner or subprocess.run
    container_name = f"vortexcode-test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    ok = False
    returncode = 1
    stage = "build"
    output_parts: list[str] = []
    temp_logs = Path(tempfile.mkdtemp(prefix="vortex-docker-gate-"))
    cleaned = True
    try:
        # 1. Build clean image from workspace (respects .dockerignore).
        rc, log, timed_out = _run_logged(
            run,
            [resolved_engine, "build", "-t", image, "-f", str(workspace_path / "Dockerfile"), str(workspace_path)],
            timeout=min(timeout, 600.0),
            log_dir=temp_logs,
            log_name="build",
        )
        output_parts.append(f"[build] rc={rc}\n{_tail(log, 5000)}")
        if rc != 0:
            returncode = rc
            stage = "build-timeout" if timed_out else "build"
            return DockerGateResult(
                ok=False,
                engine=resolved_engine,
                image=image,
                returncode=rc,
                output="\n".join(output_parts),
                cleaned=True,
                stage=stage,
                duration_seconds=time.monotonic() - started,
            )

        # 2. Run tests inside an isolated ephemeral container.
        stage = "test"
        inner_cmd = list(test_cmd or ["python", "-m", "pytest", "-q"])
        run_cmd = [
            resolved_engine,
            "run",
            "--rm",
            "--name",
            container_name,
            "--tmpfs",
            "/tmp:rw,size=256m",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "PYTEST_ADDOPTS=-p no:cacheprovider -q",
            image,
            *inner_cmd,
        ]
        rc, log, timed_out = _run_logged(
            run,
            run_cmd,
            timeout=timeout,
            log_dir=temp_logs,
            log_name="test",
        )
        returncode = rc
        ok = rc == 0 and not timed_out
        stage = "test-timeout" if timed_out else ("completed" if ok else "test")
        output_parts.append(f"[test] rc={rc}\n{_tail(log, 12000)}")
    finally:
        # 3. Guaranteed cleanup: force-remove container, temp logs, target image.
        cleanup_errors: list[str] = []
        try:
            run(
                [resolved_engine, "rm", "-f", container_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except Exception as exc:
            cleanup_errors.append(f"rm: {exc}")
        try:
            shutil.rmtree(temp_logs, ignore_errors=True)
        except Exception as exc:
            cleanup_errors.append(f"logs: {exc}")
        if temp_logs.exists():
            cleaned = False
            cleanup_errors.append("temporary log directory still exists")
        if not keep_image:
            try:
                run(
                    [resolved_engine, "rmi", "-f", image],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                    check=False,
                )
            except Exception as exc:
                cleanup_errors.append(f"rmi: {exc}")
        if cleanup_errors:
            cleaned = False
            output_parts.append("[cleanup] " + "; ".join(cleanup_errors))

    return DockerGateResult(
        ok=ok,
        engine=resolved_engine,
        image=image,
        returncode=returncode,
        output="\n".join(output_parts),
        cleaned=cleaned,
        stage=stage,
        duration_seconds=time.monotonic() - started,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VortexCode Docker/Podman test gate")
    parser.add_argument("--engine", default=None, help="docker/podman binary (default: auto)")
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--keep-image", action="store_true", help="Keep built image (container/logs are always removed)")
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--workspace", default=None)
    parser.add_argument("test_cmd", nargs="*", help="Optional command to run instead of pytest")
    args = parser.parse_args(argv)
    result = run_docker_gate(
        workspace=args.workspace,
        engine=args.engine,
        image=args.image,
        test_cmd=args.test_cmd or None,
        keep_image=args.keep_image,
        timeout=args.timeout,
    )
    print(result.format_report())
    return 0 if result.ok and result.cleaned else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
