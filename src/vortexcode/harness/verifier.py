"""
Autonomous Execution Harness & Verification Engine (DeepSeek Harness pattern).

Implements the strict engineering loop:
  Generate -> Apply Diff -> Auto-Lint/Test -> Self-Repair from Error Logs -> Commit or Rollback

Also provides the modular `ExecutionHarnessPlugin` exposing ACI tools (`apply_patch`,
`run_tests`, `harness_verify`, `harness_rollback`, `harness_trace`).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from vortexcode.agent.hooks.abstract import AbstractAgentHook
from vortexcode.environment.sandbox import SandboxVerifier
from vortexcode.harness.isolation import (
    IsolatedWorkspace,
    IsolationMode,
    apply_unified_diff,
)
from vortexcode.harness.telemetry import HarnessTraceHook, HarnessTracer
from vortexcode.plugins.base import HarnessPluginConfig, VortexPlugin


@dataclass
class CheckResult:
    name: str
    kind: str  # "lint" | "test"
    command: str
    passed: bool
    exit_code: int = 0
    duration_ms: float = 0.0
    output: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VerificationReport:
    run_id: str
    workspace: str
    passed: bool
    lint_passed: bool
    tests_passed: bool
    checks: list[CheckResult] = field(default_factory=list)
    attempts: int = 1
    rolled_back: bool = False
    isolation_mode: str = "snapshot"
    changed_files: list[str] = field(default_factory=list)
    error_log: str = ""
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "workspace": self.workspace,
            "passed": self.passed,
            "lint_passed": self.lint_passed,
            "tests_passed": self.tests_passed,
            "checks": [c.to_dict() for c in self.checks],
            "attempts": self.attempts,
            "rolled_back": self.rolled_back,
            "isolation_mode": self.isolation_mode,
            "changed_files": list(self.changed_files),
            "error_log": self.error_log,
            "duration_ms": round(self.duration_ms, 2),
        }

    def format_report(self) -> str:
        badge = "✅ PASSED" if self.passed else "❌ FAILED"
        lines = [
            f"=== ⚡ VortexCode Execution Harness Verification ({badge}) ===",
            f"Run ID    : {self.run_id} | Isolation: {self.isolation_mode} | Attempts: {self.attempts}",
            f"Lint      : {'✅ OK' if self.lint_passed else '❌ FAIL'} | Tests: {'✅ OK' if self.tests_passed else '❌ FAIL'}"
            + (" | ↩️ ROLLED BACK" if self.rolled_back else ""),
        ]
        if self.changed_files:
            lines.append("Files     : " + ", ".join(self.changed_files[:12]))
        for chk in self.checks:
            icon = "✅" if chk.passed else "❌"
            lines.append(f"  {icon} [{chk.kind.upper()}] {chk.name} ({chk.duration_ms:.0f}ms)")
            if not chk.passed and chk.output:
                excerpt = "\n".join(chk.output.strip().splitlines()[-12:])
                lines.append(f"     {excerpt}")
        return "\n".join(lines)


class ExecutionHarness:
    """Coordinates isolated workspace patching, linting, testing, and rollback."""

    def __init__(
        self,
        workspace_dir: Path,
        tracer: HarnessTracer | None = None,
        config: HarnessPluginConfig | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self.config = config or HarnessPluginConfig()
        self.tracer = tracer or HarnessTracer(self.workspace_dir, trace_dir=self.config.trace_dir)
        self.sandbox_verifier = SandboxVerifier()
        self.last_report: VerificationReport | None = None
        self._last_isolation: IsolatedWorkspace | None = None

    @staticmethod
    def _collect_source_files(workspace: Path, target_files: list[Path] | None = None) -> list[Path]:
        if target_files:
            resolved: list[Path] = []
            for tf in target_files:
                p = Path(tf)
                if not p.is_absolute():
                    p = (workspace / p).resolve()
                else:
                    p = p.resolve()
                if p.exists() and p.is_file():
                    resolved.append(p)
            return resolved

        skip = {".git", ".venv", "venv", "__pycache__", "node_modules", ".vortex_verify", ".vortex_memory"}
        found: list[Path] = []
        for root, dirs, files in os.walk(workspace):
            dirs[:] = [d for d in sorted(dirs) if d not in skip]
            for fn in sorted(files):
                p = Path(root) / fn
                if p.suffix.lower() in (".py", ".js", ".mjs", ".cjs", ".json", ".yaml", ".yml"):
                    found.append(p)
                    if len(found) >= 120:
                        return found
        return found

    def auto_detect_checks(
        self,
        workspace: Path,
        target_files: list[Path] | None = None,
        custom_test_cmd: str | None = None,
    ) -> tuple[list[tuple[str, list[str] | str]], list[tuple[str, list[str] | str]]]:
        """Auto-detect lint and test commands for the workspace."""
        ws = Path(workspace).resolve()
        lint_specs: list[tuple[str, list[str] | str]] = []
        test_specs: list[tuple[str, list[str] | str]] = []

        # Custom configured lint commands
        for idx, cmd_str in enumerate(self.config.lint_commands or [], 1):
            if cmd_str.strip():
                lint_specs.append((f"custom-lint-{idx}", cmd_str.strip()))

        src_files = self._collect_source_files(ws, target_files)
        py_files = [p for p in src_files if p.suffix.lower() == ".py"]
        js_files = [p for p in src_files if p.suffix.lower() in (".js", ".mjs", ".cjs")]

        if self.config.auto_lint:
            if py_files:
                lint_specs.append(("python-ast", ["__BUILTIN_PY_AST__"]))
                if shutil.which("ruff"):
                    lint_specs.append(("ruff-check", ["ruff", "check", "--quiet"] + [str(p) for p in py_files[:40]]))
            if js_files and shutil.which("node"):
                for jf in js_files[:10]:
                    lint_specs.append((f"node-check:{jf.name}", ["node", "--check", str(jf)]))
            json_yaml_files = [p for p in src_files if p.suffix.lower() in (".json", ".yaml", ".yml")]
            if json_yaml_files:
                lint_specs.append(("config-syntax", ["__BUILTIN_DATA_SYNTAX__"]))

        if custom_test_cmd and custom_test_cmd.strip():
            test_specs.append(("custom-tests", custom_test_cmd.strip()))
        elif self.config.test_commands:
            for idx, cmd_str in enumerate(self.config.test_commands, 1):
                if cmd_str.strip():
                    test_specs.append((f"configured-test-{idx}", cmd_str.strip()))
        elif self.config.auto_test:
            tests_dir = ws / "tests"
            has_tests = tests_dir.exists() and any(tests_dir.glob("test_*.py"))
            if has_tests and os.environ.get("VORTEX_SKIP_AUTO_UNITTEST") != "1":
                if shutil.which("pytest"):
                    test_specs.append(("pytest", ["pytest", "-q"]))
                else:
                    test_specs.append(
                        ("unittest", [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"])
                    )
            elif (ws / "package.json").exists() and shutil.which("npm"):
                try:
                    pkg = json.loads((ws / "package.json").read_text(encoding="utf-8"))
                    test_script = str((pkg.get("scripts") or {}).get("test") or "")
                    if test_script and "no test specified" not in test_script.lower():
                        test_specs.append(("npm-test", ["npm", "test", "--silent"]))
                except Exception:
                    pass

        return lint_specs, test_specs

    def _run_builtin_py_ast(self, ws: Path, target_files: list[Path] | None) -> CheckResult:
        t0 = time.perf_counter()
        py_files = [p for p in self._collect_source_files(ws, target_files) if p.suffix.lower() == ".py"]
        errs: list[str] = []
        for p in py_files:
            try:
                src = p.read_text(encoding="utf-8", errors="replace")
                s_errs, _, _ = self.sandbox_verifier.check_python_ast(src, str(p))
                for e in s_errs:
                    errs.append(f"{p.name}: {e}")
            except Exception as exc:
                errs.append(f"{p.name}: {exc}")
        dur = (time.perf_counter() - t0) * 1000.0
        return CheckResult(
            name="python-ast",
            kind="lint",
            command=f"AST check ({len(py_files)} files)",
            passed=(len(errs) == 0),
            exit_code=0 if not errs else 1,
            duration_ms=round(dur, 2),
            output="\n".join(errs[:20]) if errs else f"AST OK ({len(py_files)} Python files)",
        )

    def _run_builtin_data_syntax(self, ws: Path, target_files: list[Path] | None) -> CheckResult:
        t0 = time.perf_counter()
        files = [
            p
            for p in self._collect_source_files(ws, target_files)
            if p.suffix.lower() in (".json", ".yaml", ".yml")
        ]
        errs: list[str] = []
        for p in files[:50]:
            try:
                raw = p.read_text(encoding="utf-8", errors="replace")
                if p.suffix.lower() == ".json":
                    json.loads(raw)
                else:
                    yaml.safe_load(raw)
            except Exception as exc:
                errs.append(f"{p.name}: {exc}")
        dur = (time.perf_counter() - t0) * 1000.0
        return CheckResult(
            name="config-syntax",
            kind="lint",
            command=f"JSON/YAML check ({len(files)} files)",
            passed=(len(errs) == 0),
            exit_code=0 if not errs else 1,
            duration_ms=round(dur, 2),
            output="\n".join(errs[:15]) if errs else f"Validated {len(files)} JSON/YAML files",
        )

    def _run_command_check(
        self,
        ws: Path,
        name: str,
        kind: str,
        cmd_spec: list[str] | str,
        timeout: int = 60,
    ) -> CheckResult:
        t0 = time.perf_counter()
        cmd_display = cmd_spec if isinstance(cmd_spec, str) else " ".join(cmd_spec)
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["VORTEX_SKIP_AUTO_UNITTEST"] = "1"
        try:
            proc = subprocess.run(
                cmd_spec,
                cwd=str(ws),
                shell=isinstance(cmd_spec, str),
                capture_output=True,
                text=True,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            dur = (time.perf_counter() - t0) * 1000.0
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            return CheckResult(
                name=name,
                kind=kind,
                command=cmd_display[:180],
                passed=(proc.returncode == 0),
                exit_code=proc.returncode,
                duration_ms=round(dur, 2),
                output=out[-4000:],
            )
        except subprocess.TimeoutExpired:
            dur = (time.perf_counter() - t0) * 1000.0
            return CheckResult(
                name=name,
                kind=kind,
                command=cmd_display[:180],
                passed=False,
                exit_code=124,
                duration_ms=round(dur, 2),
                output=f"Check `{name}` timed out after {timeout}s",
            )
        except Exception as exc:
            dur = (time.perf_counter() - t0) * 1000.0
            return CheckResult(
                name=name,
                kind=kind,
                command=cmd_display[:180],
                passed=False,
                exit_code=1,
                duration_ms=round(dur, 2),
                output=str(exc),
            )

    def verify_workspace(
        self,
        workspace: Path | None = None,
        *,
        target_files: list[Path] | None = None,
        run_tests: bool = True,
        custom_test_cmd: str | None = None,
        run_id: str | None = None,
        isolation_mode: str | None = None,
    ) -> VerificationReport:
        ws = Path(workspace or self.workspace_dir).resolve()
        t0 = time.perf_counter()
        rid = run_id or self.tracer.start_run(
            mode="verify",
            role="tester",
            prompt=f"Verify {ws.name}",
            isolation_mode=isolation_mode or self.config.isolation_mode,
        )
        own_run = run_id is None

        lint_specs, test_specs = self.auto_detect_checks(
            ws, target_files=target_files, custom_test_cmd=custom_test_cmd
        )
        if not run_tests:
            test_specs = []

        checks: list[CheckResult] = []
        for name, spec in lint_specs:
            if spec == ["__BUILTIN_PY_AST__"]:
                res = self._run_builtin_py_ast(ws, target_files)
            elif spec == ["__BUILTIN_DATA_SYNTAX__"]:
                res = self._run_builtin_data_syntax(ws, target_files)
            else:
                res = self._run_command_check(ws, name, "lint", spec)
            checks.append(res)
            self.tracer.record(
                run_id=rid,
                phase="lint",
                agent_role="tester",
                command=res.command,
                status="ok" if res.passed else "error",
                duration_ms=res.duration_ms,
                lint_passed=res.passed,
                detail=f"{res.name}: {'OK' if res.passed else 'FAIL'}",
                error_excerpt="" if res.passed else res.output[:500],
                fragment_payload=res.output,
            )

        for name, spec in test_specs:
            res = self._run_command_check(ws, name, "test", spec)
            checks.append(res)
            self.tracer.record(
                run_id=rid,
                phase="test",
                agent_role="tester",
                command=res.command,
                status="ok" if res.passed else "error",
                duration_ms=res.duration_ms,
                tests_passed=res.passed,
                detail=f"{res.name}: {'OK' if res.passed else 'FAIL'}",
                error_excerpt="" if res.passed else res.output[:500],
                fragment_payload=res.output,
            )

        lint_ok = all(c.passed for c in checks if c.kind == "lint") if any(c.kind == "lint" for c in checks) else True
        tests_ok = all(c.passed for c in checks if c.kind == "test") if any(c.kind == "test" for c in checks) else True
        overall = lint_ok and tests_ok
        err_logs = [f"[{c.name}]\n{c.output}" for c in checks if not c.passed and c.output]
        report = VerificationReport(
            run_id=rid,
            workspace=str(ws),
            passed=overall,
            lint_passed=lint_ok,
            tests_passed=tests_ok,
            checks=checks,
            attempts=1,
            isolation_mode=isolation_mode or self.config.isolation_mode,
            changed_files=[str(p) for p in (target_files or [])],
            error_log="\n\n".join(err_logs),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
        self.last_report = report
        if own_run:
            self.tracer.finish_run(
                rid,
                status="verified" if overall else "verification_failed",
                verification_summary=report.to_dict(),
            )
        return report

    def run_verified_cycle(
        self,
        patch_generator: Callable[[int, str], str | dict[str, str]],
        *,
        workspace: Path | None = None,
        target_files: list[Path] | None = None,
        custom_test_cmd: str | None = None,
        isolation_mode: IsolationMode | None = None,
        max_repair_attempts: int | None = None,
        rollback_on_failure: bool | None = None,
        run_id: str | None = None,
    ) -> VerificationReport:
        """
        Execute the full DeepSeek-Harness self-healing loop:
          Generate -> Apply Patch -> Lint & Test -> Self-Repair -> Commit or Rollback.
        """
        ws = Path(workspace or self.workspace_dir).resolve()
        iso_mode: IsolationMode = isolation_mode or self.config.isolation_mode  # type: ignore[assignment]
        max_attempts = max(1, int(max_repair_attempts or self.config.max_repair_attempts))
        do_rollback = self.config.rollback_on_failure if rollback_on_failure is None else bool(rollback_on_failure)
        t0 = time.perf_counter()

        rid = run_id or self.tracer.start_run(
            mode="verified_cycle",
            role="coordinator",
            prompt="Autonomous verified patch & test loop",
            isolation_mode=iso_mode,
        )
        iso = IsolatedWorkspace(ws, mode=iso_mode)
        active_ws = iso.prepare(target_files=target_files)
        self._last_isolation = iso

        last_err_log = ""
        touched_rel: list[str] = []
        final_report: VerificationReport | None = None

        try:
            for attempt in range(1, max_attempts + 1):
                gen_t0 = time.perf_counter()
                phase_name = "generate" if attempt == 1 else "self_repair"
                patch_payload = patch_generator(attempt, last_err_log)
                self.tracer.record(
                    run_id=rid,
                    step_index=attempt,
                    phase=phase_name,
                    status="ok",
                    duration_ms=(time.perf_counter() - gen_t0) * 1000.0,
                    detail=f"Attempt {attempt}/{max_attempts}: generated patch",
                )

                # Snapshot/Apply patch inside isolated workspace
                apply_t0 = time.perf_counter()
                changed_paths: list[Path] = []
                try:
                    if isinstance(patch_payload, dict):
                        for rel_k, file_body in patch_payload.items():
                            dst = (active_ws / rel_k).resolve()
                            if dst != active_ws and active_ws not in dst.parents:
                                raise ValueError(f"Unsafe patch path outside workspace: {rel_k}")
                            if dst.is_file():
                                from vortexcode.security import backup_before_overwrite

                                backup_before_overwrite(dst)
                            iso.snapshot_file(dst)
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            dst.write_text(file_body, encoding="utf-8")
                            changed_paths.append(dst)
                    elif isinstance(patch_payload, str):
                        # Pre-snapshot diff targets when in snapshot mode
                        for ln in patch_payload.splitlines():
                            if ln.startswith("+++ ") and ln[4:].strip() != "/dev/null":
                                rel_s = ln[4:].split("\t", 1)[0].strip()
                                if rel_s.startswith(("a/", "b/")):
                                    rel_s = rel_s[2:]
                                target_patch = active_ws / rel_s.lstrip("/")
                                if target_patch.is_file():
                                    from vortexcode.security import backup_before_overwrite

                                    backup_before_overwrite(target_patch)
                                iso.snapshot_file(target_patch)
                        changed_paths = apply_unified_diff(active_ws, patch_payload)
                    else:
                        raise TypeError("patch_generator must return unified diff str or dict[path, content]")

                    for cp in changed_paths:
                        try:
                            rel_s = str(cp.relative_to(active_ws))
                        except ValueError:
                            rel_s = cp.name
                        if rel_s not in touched_rel:
                            touched_rel.append(rel_s)

                    self.tracer.record(
                        run_id=rid,
                        step_index=attempt,
                        phase="apply_diff",
                        status="ok",
                        duration_ms=(time.perf_counter() - apply_t0) * 1000.0,
                        diff_files=touched_rel,
                        detail=f"Applied changes to {len(changed_paths)} file(s)",
                    )
                except Exception as exc:
                    last_err_log = f"Patch apply error on attempt {attempt}: {exc}"
                    self.tracer.record(
                        run_id=rid,
                        step_index=attempt,
                        phase="apply_diff",
                        status="error",
                        duration_ms=(time.perf_counter() - apply_t0) * 1000.0,
                        error_excerpt=last_err_log,
                    )
                    continue

                scoped_targets = changed_paths or [active_ws / r for r in touched_rel]
                report = self.verify_workspace(
                    active_ws,
                    target_files=scoped_targets if scoped_targets else None,
                    run_tests=True,
                    custom_test_cmd=custom_test_cmd,
                    run_id=rid,
                    isolation_mode=iso.active_mode,
                )
                report.attempts = attempt
                report.changed_files = list(touched_rel)
                final_report = report

                if report.passed:
                    committed = iso.commit_to_workspace()
                    report.changed_files = [
                        str(Path(p).relative_to(ws)) if ws in Path(p).parents else Path(p).name
                        for p in committed
                    ] or touched_rel
                    report.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    self.last_report = report
                    self.tracer.finish_run(rid, status="verified", verification_summary=report.to_dict())
                    return report

                last_err_log = report.error_log or "Verification checks failed."

            # All attempts exhausted
            rolled_back = False
            if do_rollback:
                iso.rollback()
                rolled_back = True
                self.tracer.record(
                    run_id=rid,
                    step_index=max_attempts,
                    phase="rollback",
                    status="rolled_back",
                    diff_files=touched_rel,
                    detail="Rolled back changes after max repair attempts failed",
                )

            if final_report is None:
                final_report = VerificationReport(
                    run_id=rid,
                    workspace=str(ws),
                    passed=False,
                    lint_passed=False,
                    tests_passed=False,
                    attempts=max_attempts,
                    rolled_back=rolled_back,
                    isolation_mode=iso.active_mode,
                    changed_files=touched_rel,
                    error_log=last_err_log,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
            else:
                final_report.rolled_back = rolled_back
                final_report.attempts = max_attempts
                final_report.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)

            self.last_report = final_report
            self.tracer.finish_run(
                rid,
                status="rolled_back" if rolled_back else "verification_failed",
                verification_summary=final_report.to_dict(),
            )
            return final_report
        finally:
            iso.cleanup()

    def create_checkpoint(self, files: list[Path] | None = None) -> IsolatedWorkspace:
        iso = IsolatedWorkspace(self.workspace_dir, mode="snapshot")
        iso.prepare(target_files=files or self._collect_source_files(self.workspace_dir))
        self._last_isolation = iso
        return iso

    def rollback_last(self) -> str:
        if self._last_isolation is None:
            return "Нет активной контрольной точки для отката."
        reverted = self._last_isolation.rollback()
        if not reverted:
            return "Контрольная точка уже пуста или откат не требовался."
        return "↩️ Откат выполнен:\n" + "\n".join(f"  - {item}" for item in reverted[:30])


class ExecutionHarnessPlugin(VortexPlugin):
    """Modular DeepSeek-style Execution Harness plugin."""

    name = "execution_harness"
    title = "Execution & Verification Harness"
    version = "1.0.0"
    source_reference = "DeepSeek Harness (dsh / dsh-verify / dsh-hooks-lite)"
    description = "Изоляция патчей (snapshot/git worktree), авто-линт/тесты, самоисправление, откат и JSONL-трассировка."

    def __init__(self, config: HarnessPluginConfig | None = None) -> None:
        self.config = config or HarnessPluginConfig()
        super().__init__(enabled=self.config.enabled)

    def set_enabled(self, enabled: bool) -> None:
        super().set_enabled(enabled)
        self.config.enabled = bool(enabled)

    def get_hooks(self, env: Any) -> list[AbstractAgentHook]:
        tracer = getattr(env, "tracer", None)
        if tracer is None:
            return []
        return [HarnessTraceHook(tracer)]

    def get_commands(self) -> dict[str, Any]:
        return {
            "apply_patch": self._cmd_apply_patch,
            "run_tests": self._cmd_run_tests,
            "harness_verify": self._cmd_harness_verify,
            "harness_rollback": self._cmd_harness_rollback,
            "harness_trace": self._cmd_harness_trace,
            "verify_output": self._cmd_verify_output,
        }

    @staticmethod
    def _cmd_apply_patch(args: list[str], raw_action: str, env: Any) -> str:
        lines = raw_action.splitlines()
        body = "\n".join(lines[1:])
        if body.rstrip().endswith(("end_of_patch", "EOF")):
            body_lines = lines[1:-1]
            body = "\n".join(body_lines)
        if not body.strip():
            return "Usage: apply_patch\n<unified diff>\nend_of_patch"

        ws = Path(getattr(env, "workspace_dir", Path.cwd())).resolve()
        harness: ExecutionHarness = env.harness
        iso = harness.create_checkpoint()
        for ln in body.splitlines():
            if ln.startswith("+++ ") and ln[4:].strip() != "/dev/null":
                rel = ln[4:].split("\t", 1)[0].strip()
                if rel.startswith(("a/", "b/")):
                    rel = rel[2:]
                iso.snapshot_file(ws / rel.lstrip("/"))
        try:
            changed = apply_unified_diff(ws, body)
        except Exception as exc:
            iso.rollback()
            return f"❌ Patch rejected (rolled back): {exc}"

        for p in changed:
            env.edited_files.add(str(p.resolve()))
            try:
                env.memory.pin_file(p)
            except Exception:
                pass
        report = harness.verify_workspace(ws, target_files=changed, run_tests=True)
        return report.format_report()

    @staticmethod
    def _cmd_run_tests(args: list[str], raw_action: str, env: Any) -> str:
        custom_cmd = raw_action[len("run_tests") :].strip()
        ws = Path(getattr(env, "workspace_dir", Path.cwd())).resolve()
        harness: ExecutionHarness = env.harness
        report = harness.verify_workspace(
            ws,
            run_tests=True,
            custom_test_cmd=custom_cmd or None,
        )
        return report.format_report()

    @staticmethod
    def _cmd_harness_verify(args: list[str], raw_action: str, env: Any) -> str:
        ws = Path(getattr(env, "workspace_dir", Path.cwd())).resolve()
        targets: list[Path] | None = None
        if args:
            targets = [env._resolve_path(a) for a in args]
        report = env.harness.verify_workspace(ws, target_files=targets, run_tests=True)
        return report.format_report()

    @staticmethod
    def _cmd_harness_rollback(args: list[str], raw_action: str, env: Any) -> str:
        return env.harness.rollback_last()

    @staticmethod
    def _cmd_verify_output(args: list[str], raw_action: str, env: Any) -> str:
        from vortexcode.agent.output_check import verify_output

        if not args:
            return "Usage: verify_output <file_path>"
        target = env._resolve_path(args[0])
        check = verify_output(target)
        lines = [check.summary()]
        if check.preview:
            lines.append("Начало файла:\n" + check.preview)
        return "\n".join(lines)

    @staticmethod
    def _cmd_harness_trace(args: list[str], raw_action: str, env: Any) -> str:
        tracer: HarnessTracer = env.tracer
        if args:
            data = tracer.get_run_trace(args[0])
            events = data.get("events", [])
            if not events:
                return f"No trace events found for run `{args[0]}`."
            lines = [f"=== Trace `{args[0]}` ({len(events)} events) ==="]
            for ev in events[-25:]:
                lines.append(
                    f"#{ev.get('event_id')} [{ev.get('phase')}] {ev.get('agent_role')} | "
                    f"{ev.get('status')} ({ev.get('duration_ms')}ms) — {ev.get('command') or ev.get('detail')}"
                )
            return "\n".join(lines)
        runs = tracer.list_runs(limit=10)
        if not runs:
            return "No harness trace runs recorded yet."
        lines = ["=== Recent Harness Runs ==="]
        for r in runs:
            lines.append(
                f"- {r.get('run_id')} | {r.get('status')} | steps={r.get('steps')} | {r.get('started_at')}"
            )
        return "\n".join(lines)
