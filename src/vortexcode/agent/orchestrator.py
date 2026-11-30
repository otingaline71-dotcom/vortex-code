"""
Multi-Agent Orchestrator, Specialized Subagent Roles & Shared Blackboard.

Inspired by:
- `affaan-m/everything-claude-code` (ECC): specialized subagents (`architect`, `reviewer`,
  `debugger`, `tester`, `security`) and staged engineering pipelines (`feature`, `bugfix`,
  `security_audit`, `review`).
- `usestrix/strix`: coordinated multi-agent Blackboard sharing findings, artifacts,
  handoffs, and live role statuses.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vortexcode.plugins.base import OrchestratorPluginConfig, VortexPlugin
from vortexcode.plugins.project_setup import ProjectAutoConfigurator


@dataclass(frozen=True)
class SubagentRoleSpec:
    name: str
    title: str
    description: str
    system_prompt: str
    allowed_tools: tuple[str, ...]
    read_only: bool = False
    max_steps: int = 10


BUILTIN_ROLES: dict[str, SubagentRoleSpec] = {
    "architect": SubagentRoleSpec(
        name="architect",
        title="Software Architect",
        description="Анализ архитектуры, планирование модулей и контрактов без модификации кода.",
        system_prompt=(
            "Ты — Software Architect в VortexCode. Изучи структуру проекта (`find_file`, `filemap`, `project_scan`), "
            "составь четкий пошаговый архитектурный план, выяви зависимости и риски, и верни решение через `submit`."
        ),
        allowed_tools=(
            "open", "goto", "scroll_up", "scroll_down", "find_file", "search_dir", "search_file",
            "filemap", "project_scan", "mem_search", "mem_graph", "web_search", "web_read", "submit",
        ),
        read_only=True,
        max_steps=8,
    ),
    "reviewer": SubagentRoleSpec(
        name="reviewer",
        title="Code & Diff Reviewer",
        description="Ревью diff, поиск логических багов, дублирования, уязвимостей и нарушений стиля (read-only).",
        system_prompt=(
            "Ты — Senior Code Reviewer. Проверь изменения, diff, AST, потенциальные баги и безопасность "
            "(`open`, `filemap`, `vuln_scan`, `harness_verify`) и выдай структурированное ревью через `submit`."
        ),
        allowed_tools=(
            "open", "goto", "scroll_up", "scroll_down", "find_file", "search_dir", "search_file",
            "filemap", "vuln_scan", "harness_verify", "mem_search", "submit",
        ),
        read_only=True,
        max_steps=8,
    ),
    "debugger": SubagentRoleSpec(
        name="debugger",
        title="Autonomous Debugger",
        description="Локализация root-cause по traceback/логам, минимальный фикс и проверка в песочнице.",
        system_prompt=(
            "Ты — Debugger Agent. Найди первопричину ошибки (`search_dir`, `open`, `sandbox_test`), "
            "внеси минимальный точечный фикс (`edit` / `write_file`) и подтверди исправление тестами (`run_tests`) до `submit`."
        ),
        allowed_tools=(
            "open", "goto", "scroll_up", "scroll_down", "edit", "insert", "write_file",
            "str_replace_editor", "find_file", "search_dir", "search_file", "filemap",
            "sandbox_test", "run_tests", "harness_verify", "mem_search", "submit",
        ),
        read_only=False,
        max_steps=12,
    ),
    "tester": SubagentRoleSpec(
        name="tester",
        title="Verification & QA Tester",
        description="Прогон линтеров/тестов, проверка граничных случаев и авто-верификация в ExecutionHarness.",
        system_prompt=(
            "Ты — QA & Verification Tester. Прогони проверки (`harness_verify`, `run_tests`, `sandbox_test`), "
            "при необходимости добавь модульные тесты и отчитайся через `submit`."
        ),
        allowed_tools=(
            "open", "goto", "scroll_up", "scroll_down", "find_file", "search_dir", "search_file",
            "write_file", "edit", "sandbox_test", "run_tests", "harness_verify", "harness_rollback",
            "harness_trace", "submit",
        ),
        read_only=False,
        max_steps=10,
    ),
    "security": SubagentRoleSpec(
        name="security",
        title="EnIGMA Security Auditor",
        description="Аудит уязвимостей (SAST, секреты, бинарные артефакты, CTF-флаги, сетевые пробы).",
        system_prompt=(
            "Ты — EnIGMA Security Auditor. Выполни аудит (`vuln_scan`, `flag_scan`, `binary_inspect`, `http_probe`) "
            "и верни перечень находок с оценкой риска через `submit`."
        ),
        allowed_tools=(
            "open", "goto", "scroll_up", "scroll_down", "find_file", "search_dir", "search_file",
            "filemap", "vuln_scan", "flag_scan", "binary_inspect", "hex_view", "crypto_codec",
            "http_probe", "port_scan", "submit",
        ),
        read_only=True,
        max_steps=10,
    ),
}


PIPELINE_DEFINITIONS: dict[str, list[str]] = {
    "feature": ["architect", "tester", "reviewer"],
    "bugfix": ["debugger", "tester", "reviewer"],
    "security_audit": ["security", "reviewer"],
    "review": ["architect", "reviewer", "security"],
}


class Blackboard:
    """Shared thread-safe Strix-style collaboration board for multi-agent runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.findings: list[dict[str, Any]] = []
        self.artifacts: dict[str, Any] = {}
        self.handoffs: list[dict[str, Any]] = []
        self.role_statuses: dict[str, dict[str, Any]] = {
            name: {"role": name, "title": spec.title, "state": "idle", "last_task": "", "updated_at": ""}
            for name, spec in BUILTIN_ROLES.items()
        }
        self.pipeline_runs: list[dict[str, Any]] = []

    def set_role_status(self, role: str, state: str, task: str = "") -> None:
        with self._lock:
            entry = self.role_statuses.setdefault(role, {"role": role, "title": role})
            entry["state"] = state
            if task:
                entry["last_task"] = task[:180]
            entry["updated_at"] = time.strftime("%H:%M:%S")

    def post_finding(self, role: str, title: str, summary: str, *, status: str = "ok") -> None:
        with self._lock:
            self.findings.append(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "role": role,
                    "title": title[:140],
                    "summary": summary[:1200],
                    "status": status,
                }
            )
            self.findings = self.findings[-60:]

    def set_artifact(self, key: str, value: Any) -> None:
        with self._lock:
            self.artifacts[key] = value

    def record_handoff(self, from_role: str, to_role: str, note: str) -> None:
        with self._lock:
            self.handoffs.append(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "from": from_role,
                    "to": to_role,
                    "note": note[:300],
                }
            )
            self.handoffs = self.handoffs[-40:]

    def record_pipeline(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self.pipeline_runs.append(entry)
            self.pipeline_runs = self.pipeline_runs[-20:]

    def render_context_for_role(self, role: str) -> str:
        with self._lock:
            recent = list(self.findings[-5:])
        if not recent:
            return ""
        lines = [f"[Blackboard Context for `{role}`]:"]
        for f in recent:
            lines.append(f"- ({f['role']}) {f['title']}: {f['summary'][:220]}")
        return "\n".join(lines)

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "roles": list(self.role_statuses.values()),
                "findings": list(reversed(self.findings[-20:])),
                "handoffs": list(reversed(self.handoffs[-15:])),
                "pipeline_runs": list(reversed(self.pipeline_runs[-10:])),
                "artifacts_keys": list(self.artifacts.keys()),
            }


class SubagentOrchestrator:
    """Executes specialized subagents and multi-stage ECC/Strix pipelines."""

    def __init__(self, config: OrchestratorPluginConfig | None = None) -> None:
        self.config = config or OrchestratorPluginConfig()
        self.blackboard = Blackboard()

    def list_roles(self) -> list[dict[str, Any]]:
        enabled = set(self.config.enabled_roles)
        return [
            {
                "name": spec.name,
                "title": spec.title,
                "description": spec.description,
                "read_only": spec.read_only,
                "allowed_tools": list(spec.allowed_tools),
                "enabled": spec.name in enabled,
            }
            for spec in BUILTIN_ROLES.values()
        ]

    def get_status(self) -> dict[str, Any]:
        snap = self.blackboard.get_snapshot()
        return {
            "enabled": self.config.enabled,
            "default_pipeline": self.config.default_pipeline,
            "available_pipelines": dict(PIPELINE_DEFINITIONS),
            "roles_spec": self.list_roles(),
            **snap,
        }

    def _run_deterministic_role(self, spec: SubagentRoleSpec, task: str, env: Any) -> dict[str, Any]:
        """Fast deterministic analysis backend when running offline or without live LLM."""
        ws = Path(getattr(env, "workspace_dir", Path.cwd())).resolve()
        role = spec.name

        if role == "architect":
            profile = ProjectAutoConfigurator().scan(ws)
            filemap_txt = ""
            open_f = getattr(env, "open_file", None)
            if open_f and Path(open_f).exists():
                filemap_txt = env._handle_filemap(Path(open_f))
            summary = (
                f"Архитектурный обзор `{profile.project_name}`: "
                f"языки={', '.join(profile.languages) or 'n/a'}, "
                f"фреймворки={', '.join(profile.frameworks) or 'n/a'}, "
                f"ключевые файлы={', '.join(profile.key_files[:6])}.\n"
                f"Задача: {task}"
            )
            if filemap_txt:
                summary += f"\n\n{filemap_txt[:800]}"
            self.blackboard.set_artifact("project_profile", profile.model_dump())
            return {"status": "ok", "summary": summary, "backend": "deterministic_architect"}

        if role == "reviewer":
            diff = env.get_diff() if hasattr(env, "get_diff") else ""
            vuln_out = env._handle_vuln_scan(ws) if hasattr(env, "_handle_vuln_scan") else ""
            summary = (
                f"Ревью репозитория `{ws.name}` по задаче: {task}\n"
                f"Активных изменений (diff): {len(diff.splitlines())} строк.\n"
                f"{vuln_out[:900]}"
            )
            return {"status": "ok", "summary": summary, "backend": "deterministic_reviewer"}

        if role == "debugger":
            open_f = getattr(env, "open_file", None)
            if open_f and Path(open_f).exists() and hasattr(env, "_run_auto_sandbox"):
                sb = env._run_auto_sandbox(Path(open_f))
                return {
                    "status": "ok" if sb.passed else "issues_found",
                    "summary": sb.summary_report,
                    "backend": "deterministic_debugger",
                }
            report = env.harness.verify_workspace(ws, run_tests=False)
            return {
                "status": "ok" if report.passed else "issues_found",
                "summary": report.format_report(),
                "backend": "deterministic_debugger",
            }

        if role == "tester":
            report = env.harness.verify_workspace(ws, run_tests=True)
            self.blackboard.set_artifact("last_verification", report.to_dict())
            return {
                "status": "ok" if report.passed else "failed",
                "summary": report.format_report(),
                "verification": report.to_dict(),
                "backend": "execution_harness",
            }

        if role == "security":
            vuln_out = env._handle_vuln_scan(ws) if hasattr(env, "_handle_vuln_scan") else ""
            flag_out = env._handle_flag_scan(str(ws)) if hasattr(env, "_handle_flag_scan") else ""
            summary = f"{vuln_out[:1000]}\n\n{flag_out[:500]}".strip()
            return {"status": "ok", "summary": summary, "backend": "deterministic_security"}

        return {"status": "ok", "summary": f"Role `{role}` processed task: {task}", "backend": "deterministic"}

    def delegate(
        self,
        role: str,
        task: str,
        env: Any,
        *,
        agent_cfg: Any = None,
        use_llm: bool = False,
    ) -> dict[str, Any]:
        role_key = (role or "").strip().lower()
        spec = BUILTIN_ROLES.get(role_key)
        if spec is None:
            raise ValueError(f"Неизвестная роль субагента `{role}`. Доступно: {', '.join(BUILTIN_ROLES)}")
        if role_key not in self.config.enabled_roles:
            raise ValueError(f"Роль субагента `{role_key}` отключена в настройках плагина.")

        t0 = time.perf_counter()
        self.blackboard.set_role_status(role_key, "running", task)
        tracer = getattr(env, "tracer", None)
        run_id = getattr(env, "active_run_id", None) or (
            tracer.start_run(mode="subagent", role=role_key, prompt=task) if tracer else "subagent"
        )
        if tracer is not None:
            tracer.record(
                run_id=run_id,
                agent_role=role_key,
                phase="subagent",
                command=f"delegate {role_key}",
                status="running",
                detail=task[:200],
            )

        out: dict[str, Any]
        if use_llm and agent_cfg is not None:
            try:
                from vortexcode.agent.agents import DefaultAgent

                sub_cfg = agent_cfg.model_copy(deep=True)
                sub_cfg.name = f"vortex_{role_key}"
                sub_cfg.role = role_key
                sub_cfg.allowed_tools = list(spec.allowed_tools)
                sub_cfg.max_steps = min(int(self.config.max_subagent_steps), spec.max_steps)
                sub_cfg.templates.system_template = spec.system_prompt
                bb_ctx = self.blackboard.render_context_for_role(role_key)
                full_task = f"{bb_ctx}\n\nЗАДАЧА ДЛЯ РОЛИ {spec.title.upper()}:\n{task}".strip()
                sub_agent = DefaultAgent.from_config(sub_cfg)
                res = sub_agent.run(
                    env=env,
                    problem_statement=full_task,
                    output_dir=Path(env.workspace_dir) / "trajectories",
                )
                out = {
                    "status": "ok" if res.info.get("exit_status") != "exit_forfeit" else "error",
                    "summary": str(res.info.get("submission") or "Subagent finished."),
                    "steps": len(res.trajectory),
                    "backend": "llm_subagent",
                }
            except Exception as exc:
                out = self._run_deterministic_role(spec, task, env)
                out["llm_fallback_reason"] = str(exc)
        else:
            out = self._run_deterministic_role(spec, task, env)

        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        out["role"] = role_key
        out["title"] = spec.title
        out["read_only"] = spec.read_only
        out["duration_ms"] = dur_ms

        self.blackboard.post_finding(role_key, spec.title, out.get("summary", ""), status=out.get("status", "ok"))
        self.blackboard.set_role_status(role_key, "idle", task)
        if hasattr(env, "memory"):
            try:
                env.memory.record_observation(
                    title=f"Subagent {role_key}: {task[:60]}",
                    content=out.get("summary", "")[:1200],
                    kind="subagent",
                    tags=[role_key],
                )
            except Exception:
                pass
        if tracer is not None:
            tracer.record(
                run_id=run_id,
                agent_role=role_key,
                phase="subagent",
                command=f"delegate {role_key}",
                status="ok" if out.get("status") != "failed" else "error",
                duration_ms=dur_ms,
                detail=out.get("summary", "")[:240],
            )
        return out

    def run_pipeline(
        self,
        pipeline_name: str,
        task: str,
        env: Any,
        *,
        agent_cfg: Any = None,
        use_llm: bool = False,
    ) -> dict[str, Any]:
        pname = (pipeline_name or self.config.default_pipeline or "feature").strip().lower()
        roles = PIPELINE_DEFINITIONS.get(pname)
        if roles is None:
            raise ValueError(f"Неизвестный пайплайн `{pipeline_name}`. Доступно: {', '.join(PIPELINE_DEFINITIONS)}")

        active_roles = [r for r in roles if r in self.config.enabled_roles]
        t0 = time.perf_counter()
        stage_results: list[dict[str, Any]] = []
        prev_role: str | None = None

        for r in active_roles:
            if prev_role:
                self.blackboard.record_handoff(prev_role, r, f"Pipeline `{pname}` handoff")
            res = self.delegate(r, task, env, agent_cfg=agent_cfg, use_llm=use_llm)
            stage_results.append(res)
            prev_role = r

        passed = all(s.get("status") not in ("failed", "error") for s in stage_results)
        pipeline_report = {
            "pipeline": pname,
            "task": task[:200],
            "roles": active_roles,
            "passed": passed,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "stages": stage_results,
            "finished_at": time.strftime("%H:%M:%S"),
        }
        self.blackboard.record_pipeline(pipeline_report)
        return pipeline_report


class SubagentsPlugin(VortexPlugin):
    """Modular Multi-Agent Subagent & Pipeline Orchestrator plugin (ECC + Strix)."""

    name = "subagents"
    title = "Multi-Agent Subagents & Pipelines"
    version = "1.0.0"
    source_reference = "everything-claude-code + usestrix/strix"
    description = "Специализированные субагенты (architect, reviewer, debugger, tester, security), Blackboard и пайплайны."

    def __init__(self, config: OrchestratorPluginConfig | None = None) -> None:
        self.config = config or OrchestratorPluginConfig()
        super().__init__(enabled=self.config.enabled)

    def set_enabled(self, enabled: bool) -> None:
        super().set_enabled(enabled)
        self.config.enabled = bool(enabled)

    def get_commands(self) -> dict[str, Any]:
        return {
            "delegate": self._cmd_delegate,
            "orchestrate": self._cmd_orchestrate,
            "list_roles": self._cmd_list_roles,
        }

    @staticmethod
    def _cmd_delegate(args: list[str], raw_action: str, env: Any) -> str:
        if len(args) < 2:
            return "Usage: delegate <architect|reviewer|debugger|tester|security> <task>"
        role = args[0]
        task = raw_action.split(None, 2)[2].strip() if len(raw_action.split(None, 2)) >= 3 else " ".join(args[1:])
        res = env.orchestrator.delegate(role, task, env)
        return f"=== 🤖 Subagent [{res['role']}] ({res['status']}, {res['duration_ms']}ms) ===\n{res['summary']}"

    @staticmethod
    def _cmd_orchestrate(args: list[str], raw_action: str, env: Any) -> str:
        if not args:
            return "Usage: orchestrate <feature|bugfix|security_audit|review> [<task>]"
        pname = args[0]
        parts = raw_action.split(None, 2)
        task = parts[2].strip() if len(parts) >= 3 else "Audit and verify current workspace"
        res = env.orchestrator.run_pipeline(pname, task, env)
        lines = [
            f"=== 🧩 Pipeline `{res['pipeline']}` ({'✅ PASSED' if res['passed'] else '⚠️ ISSUES'}, {res['duration_ms']}ms) ==="
        ]
        for st in res["stages"]:
            lines.append(f"\n--- [{st['role']}] {st['status']} ---\n{st['summary'][:600]}")
        return "\n".join(lines)

    @staticmethod
    def _cmd_list_roles(args: list[str], raw_action: str, env: Any) -> str:
        roles = env.orchestrator.list_roles()
        lines = ["=== 🤖 Subagent Roles & Pipelines ==="]
        for r in roles:
            ro = "READ-ONLY" if r["read_only"] else "RW"
            lines.append(f"  • {r['name']} ({ro}) — {r['description']}")
        lines.append("Pipelines: " + ", ".join(PIPELINE_DEFINITIONS.keys()))
        return "\n".join(lines)
