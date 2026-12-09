"""
Deterministic Step-by-Step Telemetry & Audit Trail for VortexCode Execution Harness.

Inspired by DeepSeek Harness (`dsh-verify`):
- Writes immutable audit trails (`timeline.jsonl`, `fragments.jsonl`, `run_meta.json`)
  under `<workspace>/.vortex_verify/<run_id>/`.
- Maintains a thread-safe in-memory ring buffer for real-time Web Inspector streaming.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from vortexcode.agent.hooks.abstract import AbstractAgentHook
from vortexcode.security import redact_secrets
from vortexcode.types import AgentInfo, StepOutput, Trajectory


@dataclass
class TraceEvent:
    event_id: int
    run_id: str
    step_index: int
    timestamp: float
    iso_time: str
    agent_role: str = "coordinator"
    phase: str = "tool_exec"
    command: str = ""
    status: str = "ok"
    duration_ms: float = 0.0
    lint_passed: bool | None = None
    tests_passed: bool | None = None
    diff_files: list[str] = field(default_factory=list)
    detail: str = ""
    error_excerpt: str = ""
    fragment_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _infer_phase(command: str, observation: str, done: bool) -> str:
    first = (command or "").strip().splitlines()[0].strip().lower() if command else ""
    cmd = first.split()[0] if first.split() else ""
    if cmd == "submit" or done:
        return "submit"
    if cmd in ("apply_patch", "write_file", "create_file", "save_file", "edit", "insert", "str_replace_editor", "create"):
        return "apply_diff"
    if cmd in ("sandbox_test", "test_file", "verify", "harness_verify", "run_tests"):
        if "ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ" in observation or "❌" in observation or "FAILED" in observation:
            return "self_repair"
        return "test"
    if cmd in ("harness_rollback",):
        return "rollback"
    if cmd in ("delegate", "orchestrate"):
        return "subagent"
    return "tool_exec"


class HarnessTracer:
    """Thread-safe JSONL execution tracer with real-time snapshot API."""

    def __init__(self, workspace_dir: Path, trace_dir: str = ".vortex_verify", max_events: int = 500) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self.base_dir = self.workspace_dir / trace_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._next_id = 1
        self._events: deque[TraceEvent] = deque(maxlen=max_events)
        self._runs: dict[str, dict[str, Any]] = {}
        self._load_existing_runs()

    def _run_dir(self, run_id: str) -> Path:
        safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in run_id)
        d = self.base_dir / (safe_id or "default")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _load_existing_runs(self) -> None:
        try:
            metas = sorted(self.base_dir.glob("*/run_meta.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for mp in metas[:20]:
                try:
                    data = json.loads(mp.read_text(encoding="utf-8"))
                    rid = str(data.get("run_id") or mp.parent.name)
                    self._runs[rid] = data
                except Exception:
                    continue
        except Exception:
            pass

    def start_run(
        self,
        run_id: str | None = None,
        *,
        mode: str = "hybrid",
        role: str = "coordinator",
        prompt: str = "",
        isolation_mode: str = "snapshot",
    ) -> str:
        rid = run_id or f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        run_dir = self._run_dir(rid)
        meta = {
            "run_id": rid,
            "mode": mode,
            "role": role,
            "prompt": prompt[:400],
            "isolation_mode": isolation_mode,
            "status": "running",
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None,
            "steps": 0,
            "verification_summary": None,
        }
        with self._lock:
            self._runs[rid] = meta
            try:
                (run_dir / "run_meta.json").write_text(
                    json.dumps(meta, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception:
                pass
        return rid

    def record(
        self,
        *,
        run_id: str,
        step_index: int = 0,
        agent_role: str = "coordinator",
        phase: str = "tool_exec",
        command: str = "",
        status: str = "ok",
        duration_ms: float = 0.0,
        lint_passed: bool | None = None,
        tests_passed: bool | None = None,
        diff_files: list[str] | None = None,
        detail: str = "",
        error_excerpt: str = "",
        fragment_payload: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TraceEvent:
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
        run_dir = self._run_dir(run_id)

        with self._lock:
            eid = self._next_id
            self._next_id += 1
            frag_id: str | None = None
            if fragment_payload is not None:
                frag_id = f"frag_{eid:05d}"
                frag_entry = {
                    "fragment_id": frag_id,
                    "event_id": eid,
                    "run_id": run_id,
                    "phase": phase,
                    "iso_time": iso,
                    "payload": redact_secrets(fragment_payload)[:20000],
                }
                try:
                    with (run_dir / "fragments.jsonl").open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(frag_entry, ensure_ascii=False) + "\n")
                except Exception:
                    pass

            ev = TraceEvent(
                event_id=eid,
                run_id=run_id,
                step_index=step_index,
                timestamp=round(now, 4),
                iso_time=iso,
                agent_role=agent_role,
                phase=phase,
                command=redact_secrets(command)[:240],
                status=status,
                duration_ms=round(float(duration_ms), 2),
                lint_passed=lint_passed,
                tests_passed=tests_passed,
                diff_files=list(diff_files or []),
                detail=redact_secrets(detail)[:800],
                error_excerpt=redact_secrets(error_excerpt)[:600],
                fragment_id=frag_id,
                metadata=dict(metadata or {}),
            )
            self._events.append(ev)

            if run_id not in self._runs:
                self._runs[run_id] = {
                    "run_id": run_id,
                    "mode": "hybrid",
                    "role": agent_role,
                    "prompt": "",
                    "isolation_mode": "snapshot",
                    "status": "running",
                    "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "finished_at": None,
                    "steps": 0,
                    "verification_summary": None,
                }
            self._runs[run_id]["steps"] = max(self._runs[run_id].get("steps", 0), step_index)

            try:
                with (run_dir / "timeline.jsonl").open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")
            except Exception:
                pass
            return ev

    def finish_run(
        self,
        run_id: str,
        *,
        status: str = "completed",
        verification_summary: dict[str, Any] | None = None,
    ) -> None:
        run_dir = self._run_dir(run_id)
        with self._lock:
            meta = self._runs.setdefault(
                run_id,
                {
                    "run_id": run_id,
                    "mode": "hybrid",
                    "role": "coordinator",
                    "prompt": "",
                    "isolation_mode": "snapshot",
                    "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "steps": 0,
                },
            )
            meta["status"] = status
            meta["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            if verification_summary is not None:
                meta["verification_summary"] = verification_summary
            try:
                (run_dir / "run_meta.json").write_text(
                    json.dumps(meta, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception:
                pass

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            runs = list(self._runs.values())
        runs.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
        return runs[:limit]

    def get_run_trace(self, run_id: str) -> dict[str, Any]:
        run_dir = self._run_dir(run_id)
        meta = dict(self._runs.get(run_id) or {})
        meta_path = run_dir / "run_meta.json"
        if not meta and meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {"run_id": run_id}

        events: list[dict[str, Any]] = []
        tl_path = run_dir / "timeline.jsonl"
        if tl_path.exists():
            try:
                for line in tl_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.strip():
                        events.append(json.loads(line))
            except Exception:
                pass
        if not events:
            with self._lock:
                events = [ev.to_dict() for ev in self._events if ev.run_id == run_id]

        fragments: list[dict[str, Any]] = []
        frag_path = run_dir / "fragments.jsonl"
        if frag_path.exists():
            try:
                for line in frag_path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]:
                    if line.strip():
                        fragments.append(json.loads(line))
            except Exception:
                pass

        return {"meta": meta, "events": events, "fragments": fragments}

    def get_live_snapshot(self, since_id: int = 0, limit: int = 120) -> dict[str, Any]:
        with self._lock:
            filtered = [ev.to_dict() for ev in self._events if ev.event_id > since_id]
            last_id = self._events[-1].event_id if self._events else since_id
            runs = list(self._runs.values())
        runs.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
        return {
            "last_event_id": last_id,
            "events": filtered[-limit:],
            "runs": runs[:20],
        }


class HarnessTraceHook(AbstractAgentHook):
    """Agent lifecycle hook forwarding step execution telemetry into HarnessTracer."""

    def __init__(self, tracer: HarnessTracer, agent_role: str = "coordinator") -> None:
        self.tracer = tracer
        self.agent_role = agent_role
        self.agent: Any = None
        self.run_id: str = ""
        self.step_index: int = 0
        self._step_t0: float = 0.0
        self._action_t0: float = 0.0

    def on_init(self, *, agent: Any) -> None:
        self.agent = agent
        role = getattr(agent, "role", None) or self.agent_role
        self.agent_role = str(role)

    def on_run_start(self) -> None:
        self.step_index = 0
        ps = getattr(self.agent, "problem_statement", None)
        ps_id = getattr(ps, "id", None) or uuid.uuid4().hex[:6]
        mode = getattr(self.agent, "mode", "hybrid")
        prompt = ""
        if ps is not None and hasattr(ps, "get_problem_statement"):
            try:
                prompt = str(ps.get_problem_statement())[:300]
            except Exception:
                pass
        iso_mode = "snapshot"
        env = getattr(self.agent, "env", None)
        if env is not None and hasattr(env, "plugins_settings"):
            iso_mode = str(env.plugins_settings.execution_harness.isolation_mode)
        self.run_id = self.tracer.start_run(
            run_id=f"{ps_id}_{int(time.time())}",
            mode=mode,
            role=self.agent_role,
            prompt=prompt,
            isolation_mode=iso_mode,
        )
        if env is not None:
            env.active_run_id = self.run_id
        if self.agent is not None and hasattr(self.agent, "info"):
            self.agent.info["run_id"] = self.run_id
        self.tracer.record(
            run_id=self.run_id,
            step_index=0,
            agent_role=self.agent_role,
            phase="run_start",
            status="ok",
            detail=f"Старт запуска ({mode})",
        )

    def on_step_start(self) -> None:
        self.step_index += 1
        self._step_t0 = time.perf_counter()

    def on_actions_generated(self, *, step: StepOutput) -> None:
        if not self.run_id:
            return
        dur_ms = (time.perf_counter() - self._step_t0) * 1000.0 if self._step_t0 else 0.0
        first_cmd = (step.action or "").splitlines()[0][:140] if step.action else ""
        self.tracer.record(
            run_id=self.run_id,
            step_index=self.step_index,
            agent_role=getattr(step, "agent_role", None) or self.agent_role,
            phase="generate",
            command=first_cmd,
            status="ok",
            duration_ms=dur_ms,
            detail=(step.thought or "")[:240],
        )

    def on_action_started(self, *, step: StepOutput) -> None:
        self._action_t0 = time.perf_counter()

    def on_action_executed(self, *, step: StepOutput) -> None:
        if not self.run_id:
            return
        dur_ms = (time.perf_counter() - self._action_t0) * 1000.0 if self._action_t0 else (step.execution_time * 1000.0)
        obs = step.observation or ""
        env = getattr(self.agent, "env", None)
        lint_ok = getattr(env, "last_sandbox_passed", None) if env is not None else None
        phase = getattr(step, "phase", None) or _infer_phase(step.action, obs, step.done)
        is_err = (
            "Error:" in obs
            or "ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ" in obs
            or "❌" in obs
            or "was NOT applied" in obs
            or step.exit_status == "exit_forfeit"
        )
        edited = sorted(getattr(env, "edited_files", set())) if env is not None else []
        self.tracer.record(
            run_id=self.run_id,
            step_index=self.step_index,
            agent_role=getattr(step, "agent_role", None) or self.agent_role,
            phase=phase,
            command=(step.action or "").splitlines()[0][:160] if step.action else "",
            status="error" if is_err else "ok",
            duration_ms=dur_ms,
            lint_passed=lint_ok,
            tests_passed=getattr(step, "verification_passed", None),
            diff_files=[Path(p).name for p in edited[-8:]],
            detail=obs.splitlines()[0][:240] if obs else "done",
            error_excerpt=obs[:500] if is_err else "",
            fragment_payload=obs[:15000] if obs else None,
        )

    def on_step_done(self, *, step: StepOutput, info: AgentInfo) -> None:
        pass

    def on_run_done(self, *, trajectory: Trajectory, info: AgentInfo) -> None:
        if not self.run_id:
            return
        exit_st = str(info.get("exit_status") or "completed")
        verif = info.get("verification") if isinstance(info, dict) else None
        self.tracer.finish_run(
            self.run_id,
            status=exit_st,
            verification_summary=verif if isinstance(verif, dict) else None,
        )
