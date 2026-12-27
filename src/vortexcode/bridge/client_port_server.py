"""
VortexCode Client Port Listener Server (FastAPI + Uvicorn).

Listens on a configurable local port (default: 8765) to:
1. Accept incoming Agent Task Requests (SWE / OpenCode / EnIGMA Cybersecurity / Subagent Pipelines)
2. Accept File, Image, Binary, Archive, and URL Attachments
3. Register & Bridge Google Colab Local LLM GPU Tunnels (or Reverse-Poll Workers)
4. Expose an OpenAI-compatible `/v1/chat/completions` & `/v1/models` Unified Proxy Gateway (with SSE)
5. Expose Real-Time Telemetry APIs for Execution Harness, LLM Router, Persistent Memory,
   Subagent Orchestrator, Modular Plugins, Project Auto-Setup, and Agent-Reach
6. Serve the Interactive Web UI & Trajectory Inspector
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Literal

import uvicorn
import yaml
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from vortexcode import CONFIG_DIR, PACKAGE_DIR, REPO_ROOT, __version__
from vortexcode.agent.agents import DefaultAgent, DefaultAgentConfig
from vortexcode.agent.hooks.abstract import CallbackAgentHook
from vortexcode.agent.orchestrator import BUILTIN_ROLES
from vortexcode.agent.problem_statement import (
    CyberTargetStatement,
    MultimodalAttachmentStatement,
    TextProblemStatement,
)
from vortexcode.bridge.colab_connector import ColabBridgeManager
from vortexcode.bridge.free_llm_router import get_free_router
from vortexcode.bridge.proxy_gateway import UnifiedLLMProxy
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
from vortexcode.model_center.api import create_model_center_router
from vortexcode.plugins.project_setup import ProjectAutoConfigurator
from vortexcode.plugins.web_reach import WebReachEngine
from vortexcode.three_d.api import create_three_d_router
from vortexcode.three_d.manager import create_game_manager


class ColabRegisterRequest(BaseModel):
    tunnel_url: str
    model_name: str = "huihui-coder:latest"
    backend: str = "colab-gpu"


class ColabJobResultRequest(BaseModel):
    job_id: str
    result: dict[str, Any]


class AttachmentAddRequest(BaseModel):
    path_or_url: str | None = None
    filename: str | None = None
    base64_content: str | None = None


class ACICommandRequest(BaseModel):
    command: str
    workspace_dir: str | None = None


class AgentTaskRequest(BaseModel):
    prompt: str
    mode: Literal[
        "coder", "swe", "cybersec", "audit", "hybrid", "docs", "math-lean"
    ] = "hybrid"
    workspace_dir: str | None = None
    attachments: list[str] = Field(default_factory=list)
    inline_attachments: list[dict[str, str]] = Field(default_factory=list)
    colab_url: str | None = None
    model_name: str | None = None
    max_steps: int = 15
    role: str | None = None
    pipeline: str | None = None


class HarnessVerifyRequest(BaseModel):
    workspace_dir: str | None = None
    target_files: list[str] = Field(default_factory=list)
    run_tests: bool = True
    custom_test_cmd: str | None = None


class InheritRepairRequest(BaseModel):
    file_path: str | None = None
    custom_test_cmd: str | None = None


class InheritRollbackRequest(BaseModel):
    file_path: str
    generation: int | None = None


class RouterStrategyRequest(BaseModel):
    strategy: str


class RouterSelectRequest(BaseModel):
    model: str


class RouterApiKeyRequest(BaseModel):
    provider: str
    api_key: str
    append: bool = False


class MemoryDecisionRequest(BaseModel):
    title: str
    rationale: str
    files: list[str] = Field(default_factory=list)


class DelegateRequest(BaseModel):
    role: str
    task: str
    use_llm: bool = False


class PipelineRequest(BaseModel):
    pipeline: str = "feature"
    task: str
    use_llm: bool = False


class PluginToggleRequest(BaseModel):
    enabled: bool


class ProjectSetupRequest(BaseModel):
    overwrite: bool = False


class ReachSearchRequest(BaseModel):
    query: str
    limit: int = 6


class ReachReadRequest(BaseModel):
    url: str


def _verify_control_token(x_vortex_token: str | None) -> None:
    expected = os.environ.get("VORTEX_CONTROL_TOKEN", "").strip()
    if expected and (x_vortex_token or "").strip() != expected:
        raise HTTPException(status_code=401, detail="Invalid or missing X-Vortex-Token")


class VortexRuntimeState:
    def __init__(self, workspace_dir: Path | None = None, port: int = 8765):
        self.workspace_dir = (workspace_dir or REPO_ROOT).resolve()
        self.port = port
        self.colab = ColabBridgeManager()
        self.env = VortexEnv(EnvironmentConfig(workspace_dir=self.workspace_dir))
        self.env.start()
        self.proxy = UnifiedLLMProxy(
            colab_manager=self.colab,
            router=get_free_router(),
            config=self.env.plugins_settings.llm_router,
        )
        self.live_events: list[dict[str, Any]] = []
        self.trajectories_dir = self.workspace_dir / "trajectories"
        self.trajectories_dir.mkdir(parents=True, exist_ok=True)

    def load_agent_config(self, mode: str) -> DefaultAgentConfig:
        coder_cfg = CONFIG_DIR / "coder.yaml"
        swe_cfg = coder_cfg if coder_cfg.exists() else CONFIG_DIR / "default.yaml"
        config_map = {
            "coder": swe_cfg,
            "swe": swe_cfg,
            "hybrid": CONFIG_DIR / "default.yaml",
            "cybersec": CONFIG_DIR / "cybersec_enigma.yaml",
            "audit": CONFIG_DIR / "vuln_audit.yaml",
        }
        cfg_path = config_map.get(mode, CONFIG_DIR / "default.yaml")
        if cfg_path.exists():
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            cfg = DefaultAgentConfig.model_validate(raw.get("agent", raw))
        else:
            cfg = DefaultAgentConfig(mode=mode)  # type: ignore
        from vortexcode.agent.mode_prompts import apply_mode_overrides

        cfg = apply_mode_overrides(cfg, mode)
        try:
            from vortexcode.model_center.integration import apply_registry_override

            cfg = apply_registry_override(cfg)
        except Exception:
            pass
        return cfg


def create_app(workspace_dir: Path | None = None, port: int = 8765) -> FastAPI:
    state = VortexRuntimeState(workspace_dir=workspace_dir, port=port)

    app = FastAPI(
        title="VortexCode Agent Harness & Colab Bridge API",
        version=__version__,
        description="Local Client Port Server for OpenCode SWE + EnIGMA Cybersecurity Agent Harness with Unified LLM Proxy, Execution Harness Telemetry, 3D Game Studio & Web Inspector.",
    )
    if callable(getattr(state.env, "get_3d_manager", None)):
        games3d = state.env.get_3d_manager()
    else:
        games3d = create_game_manager(state.env.workspace_dir, state.env.desktop_dir)
    app.state.games3d = games3d
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.vortex = state

    # -------------------------------------------------------------------------
    # Health & Status
    # -------------------------------------------------------------------------
    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "app": "VortexCode",
            "version": __version__,
            "client_port": state.port,
            "workspace_dir": str(state.env.workspace_dir),
            "env_state": state.env.get_state(),
            "colab": state.colab.get_status(),
            "attachments_count": len(state.env.attachments.records),
            "plugins": state.env.plugin_manager.list_plugins(),
            "router_summary": state.proxy.router.get_active_summary(),
        }

    # -------------------------------------------------------------------------
    # Google Colab Bridge & Unified OpenAI Proxy Endpoints
    # -------------------------------------------------------------------------
    @app.get("/api/colab/status")
    def colab_status() -> dict[str, Any]:
        return state.colab.get_status()

    @app.post("/api/colab/register")
    def colab_register(req: ColabRegisterRequest) -> dict[str, Any]:
        status = state.colab.register_node(
            tunnel_url=req.tunnel_url,
            model_name=req.model_name,
            backend=req.backend,
        )
        state.colab.ping_node()
        return status

    @app.post("/api/colab/ping")
    def colab_ping() -> dict[str, Any]:
        ok = state.colab.ping_node()
        return {"reachable": ok, **state.colab.get_status()}

    @app.get("/api/colab/poll_job")
    def colab_poll_job() -> dict[str, Any]:
        job = state.colab.poll_next_job()
        return {"job": job}

    @app.post("/api/colab/submit_job_result")
    def colab_submit_job_result(req: ColabJobResultRequest) -> dict[str, Any]:
        ok = state.colab.complete_job(req.job_id, req.result)
        return {"ok": ok}

    @app.get("/v1/models")
    def proxy_list_models() -> dict[str, Any]:
        return state.proxy.list_models()

    @app.post("/v1/chat/completions")
    @app.post("/api/colab/completions")
    def proxy_chat_completions(payload: dict[str, Any]) -> Any:
        if payload.get("stream"):
            return StreamingResponse(
                state.proxy.stream_chat_completions(payload),
                media_type="text/event-stream",
            )
        return state.proxy.chat_completions(payload)

    # -------------------------------------------------------------------------
    # Attachments Endpoints (Files, Images, Binaries, Archives, URLs)
    # -------------------------------------------------------------------------
    @app.get("/api/attachments")
    def list_attachments() -> dict[str, Any]:
        return {
            "attachments": state.env.attachments.list_info(),
            "prompt_preview": state.env.attachments.render_for_prompt(include_base64_images=False),
        }

    @app.post("/api/attachments/add")
    def add_attachment(req: AttachmentAddRequest) -> dict[str, Any]:
        try:
            if req.base64_content and req.filename:
                rec = state.env.attachments.attach_base64(req.filename, req.base64_content)
            elif req.path_or_url:
                target = req.path_or_url.strip()
                if target.startswith(("http://", "https://")):
                    rec = state.env.attachments.attach_url(target)
                else:
                    rec = state.env.attachments.attach_path(target)
            else:
                raise HTTPException(status_code=400, detail="Provide path_or_url or (filename + base64_content)")
            return {"status": "attached", "attachment": rec.to_info()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/attachments")
    def clear_attachments() -> dict[str, Any]:
        state.env.attachments.clear()
        return {"status": "cleared", "attachments": []}

    # -------------------------------------------------------------------------
    # Direct ACI & CyberSec Command Execution on Client Port
    # -------------------------------------------------------------------------
    @app.post("/api/aci/exec")
    def exec_aci_command(req: ACICommandRequest) -> dict[str, Any]:
        if req.workspace_dir:
            ws = Path(req.workspace_dir).expanduser().resolve()
            if ws.exists() and ws.is_dir():
                state.env.cwd = ws
        output = state.env.communicate(req.command)
        return {
            "command": req.command,
            "observation": output,
            "state": state.env.get_state(),
        }

    # -------------------------------------------------------------------------
    # Full Agent Harness Run Endpoint
    # -------------------------------------------------------------------------
    @app.post("/api/agent/run")
    def run_agent_task(req: AgentTaskRequest) -> dict[str, Any]:
        if req.workspace_dir:
            ws = Path(req.workspace_dir).expanduser().resolve()
            if ws.exists() and ws.is_dir():
                state.env.workspace_dir = ws
                state.env.cwd = ws

        for item in req.inline_attachments:
            fname = item.get("filename") or "uploaded_file"
            b64 = item.get("base64_content") or ""
            if b64:
                try:
                    state.env.attachments.attach_base64(fname, b64)
                except Exception:
                    pass

        for path_or_url in req.attachments:
            try:
                if path_or_url.startswith(("http://", "https://")):
                    state.env.attachments.attach_url(path_or_url)
                else:
                    state.env.attachments.attach_path(path_or_url)
            except Exception:
                pass

        cfg = state.load_agent_config(req.mode)
        cfg.max_steps = req.max_steps
        if hasattr(cfg.model, "colab_url"):
            cfg.model.colab_url = req.colab_url or state.colab.state.colab_tunnel_url or f"http://127.0.0.1:{state.port}"
        if req.model_name and hasattr(cfg.model, "name"):
            cfg.model.name = req.model_name

        if req.pipeline:
            pipe_res = state.env.orchestrator.run_pipeline(
                req.pipeline,
                req.prompt,
                state.env,
                agent_cfg=cfg,
                use_llm=True,
            )
            return {
                "status": "completed",
                "mode": req.mode,
                "pipeline": pipe_res,
                "info": {"exit_status": "submitted" if pipe_res.get("passed") else "pipeline_issues"},
                "trajectory": [],
                "diff": state.env.get_diff(),
                "attachments": state.env.attachments.list_info(),
            }

        if req.role and req.role in BUILTIN_ROLES:
            spec = BUILTIN_ROLES[req.role]
            cfg.role = spec.name
            cfg.allowed_tools = list(spec.allowed_tools)
            cfg.templates.system_template = spec.system_prompt

        agent = DefaultAgent.from_config(cfg)
        state.live_events.clear()
        agent.add_hook(CallbackAgentHook(lambda ev, data: state.live_events.append({"event": ev, **data})))

        if req.mode == "cybersec":
            ps = CyberTargetStatement(text=req.prompt, category="ctf")
        elif state.env.attachments.records:
            ps = MultimodalAttachmentStatement(text=req.prompt)
        else:
            ps = TextProblemStatement(text=req.prompt)

        result = agent.run(
            env=state.env,
            problem_statement=ps,
            output_dir=state.trajectories_dir,
        )
        return {
            "status": "completed",
            "problem_id": ps.id,
            "mode": req.mode,
            "info": result.info,
            "trajectory": result.trajectory,
            "diff": state.env.get_diff(),
            "attachments": state.env.attachments.list_info(),
            "traj_file": str(agent.traj_path) if agent.traj_path else None,
        }

    # -------------------------------------------------------------------------
    # DeepSeek-Style Execution Harness & Real-Time Trace Endpoints
    # -------------------------------------------------------------------------
    @app.get("/api/harness/status")
    def harness_status() -> dict[str, Any]:
        last_rep = state.env.harness.last_report.to_dict() if state.env.harness.last_report else None
        return {
            "enabled": state.env.plugins_settings.execution_harness.enabled,
            "isolation_mode": state.env.plugins_settings.execution_harness.isolation_mode,
            "auto_lint": state.env.plugins_settings.execution_harness.auto_lint,
            "auto_test": state.env.plugins_settings.execution_harness.auto_test,
            "last_report": last_rep,
            "runs": state.env.tracer.list_runs(limit=20),
        }

    @app.get("/api/harness/live")
    def harness_live(since_id: int = 0, limit: int = 120) -> dict[str, Any]:
        return state.env.tracer.get_live_snapshot(since_id=since_id, limit=limit)

    @app.get("/api/harness/runs/{run_id}")
    def harness_run_detail(run_id: str) -> dict[str, Any]:
        return state.env.tracer.get_run_trace(run_id)

    @app.post("/api/harness/verify")
    def harness_verify(
        req: HarnessVerifyRequest | None = None,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        body = req or HarnessVerifyRequest()
        ws = Path(body.workspace_dir).expanduser().resolve() if body.workspace_dir else state.env.workspace_dir
        targets = [Path(t) for t in body.target_files] if body.target_files else None
        report = state.env.harness.verify_workspace(
            ws,
            target_files=targets,
            run_tests=body.run_tests,
            custom_test_cmd=body.custom_test_cmd,
        )
        return report.to_dict()

    @app.post("/api/harness/rollback")
    def harness_rollback(x_vortex_token: str | None = Header(default=None)) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        msg = state.env.harness.rollback_last()
        return {"status": "ok", "message": msg}

    @app.get("/api/harness/lineage")
    def harness_lineage(file: str | None = None) -> dict[str, Any]:
        target = state.env._resolve_path(file) if file else None
        entries = state.env.inheritance.get_lineage(target)
        return {
            "enabled": state.env.plugins_settings.code_inheritance.enabled,
            "auto_inherit_on_write": state.env.plugins_settings.code_inheritance.auto_inherit_on_write,
            "auto_self_repair": state.env.plugins_settings.code_inheritance.auto_self_repair,
            "count": len(entries),
            "lineage": entries,
        }

    @app.post("/api/harness/inherit_repair")
    def harness_inherit_repair(
        req: InheritRepairRequest | None = None,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        body = req or InheritRepairRequest()
        target = state.env._resolve_path(body.file_path) if body.file_path else state.env.open_file
        if target is None:
            raise HTTPException(status_code=400, detail="Provide file_path or open a file first")
        return state.env.inheritance.self_repair_file(
            Path(target),
            custom_test_cmd=body.custom_test_cmd,
            harness=state.env.harness,
        )

    @app.post("/api/harness/inherit_rollback")
    def harness_inherit_rollback(
        req: InheritRollbackRequest,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        target = state.env._resolve_path(req.file_path, for_write=True)
        msg = state.env.inheritance.rollback_to_generation(target, generation=req.generation)
        return {"status": "ok", "message": msg}

    @app.get("/api/events/stream")
    async def events_stream(since_id: int = 0) -> StreamingResponse:
        async def _gen():
            last_id = since_id
            for _ in range(300):
                snap = state.env.tracer.get_live_snapshot(since_id=last_id, limit=50)
                if snap["events"]:
                    last_id = snap["last_event_id"]
                    yield f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
                else:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(1.0)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    # -------------------------------------------------------------------------
    # OmniRoute / freellmapi LLM Router Pool Endpoints
    # -------------------------------------------------------------------------
    @app.get("/api/router/status")
    def router_status() -> dict[str, Any]:
        return state.proxy.get_dashboard_state()

    @app.post("/api/router/refresh")
    def router_refresh(x_vortex_token: str | None = Header(default=None)) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        return state.proxy.router.refresh_catalog(force=True)

    @app.post("/api/router/strategy")
    def router_strategy(
        req: RouterStrategyRequest,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        try:
            msg = state.proxy.router.set_strategy(req.strategy)
            return {"status": "ok", "message": msg, "strategy": state.proxy.router.get_strategy()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/router/select")
    def router_select(
        req: RouterSelectRequest,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        try:
            msg = state.proxy.router.set_preferred_model(req.model)
            return {"status": "ok", "message": msg, "preferred_model": state.proxy.router.get_preferred_model()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/router/reset")
    def router_reset(x_vortex_token: str | None = Header(default=None)) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        state.proxy.router.clear_cooldowns()
        return {"status": "ok", "message": "All cooldowns and circuit breakers reset."}

    @app.post("/api/router/apikey")
    def router_apikey(
        req: RouterApiKeyRequest,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        try:
            if req.append:
                msg = state.proxy.router.add_api_key(req.provider, req.api_key)
            else:
                msg = state.proxy.router.set_api_key(req.provider, req.api_key)
            return {"status": "ok", "message": msg}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------------------------------------------------------------
    # Persistent SQLite FTS5 Memory & File Change Graph (`claude-mem`)
    # -------------------------------------------------------------------------
    @app.get("/api/memory/state")
    def memory_state() -> dict[str, Any]:
        return state.env.memory.get_memory_dashboard_state()

    @app.get("/api/memory/search")
    def memory_search(q: str = "", kind: str | None = None, limit: int = 12) -> dict[str, Any]:
        return {"query": q, "results": state.env.memory.search_memory(q, kind=kind, limit=limit)}

    @app.get("/api/memory/graph")
    def memory_graph() -> dict[str, Any]:
        return state.env.memory.get_file_change_graph()

    @app.post("/api/memory/compress")
    def memory_compress() -> dict[str, Any]:
        summary = state.env.memory.compress_session()
        return {"status": "compressed", "summary": summary}

    @app.post("/api/memory/decision")
    def memory_decision(req: MemoryDecisionRequest) -> dict[str, Any]:
        did = state.env.memory.record_decision(req.title, req.rationale, files=req.files)
        return {"status": "saved", "decision_id": did}

    # -------------------------------------------------------------------------
    # Multi-Agent Subagent Orchestrator & Blackboard (ECC + Strix)
    # -------------------------------------------------------------------------
    @app.get("/api/orchestrator/status")
    def orchestrator_status() -> dict[str, Any]:
        return state.env.orchestrator.get_status()

    @app.post("/api/orchestrator/delegate")
    def orchestrator_delegate(
        req: DelegateRequest,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        try:
            cfg = state.load_agent_config("hybrid") if req.use_llm else None
            return state.env.orchestrator.delegate(req.role, req.task, state.env, agent_cfg=cfg, use_llm=req.use_llm)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/orchestrator/pipeline")
    def orchestrator_pipeline(
        req: PipelineRequest,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        try:
            cfg = state.load_agent_config("hybrid") if req.use_llm else None
            return state.env.orchestrator.run_pipeline(req.pipeline, req.task, state.env, agent_cfg=cfg, use_llm=req.use_llm)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------------------------------------------------------------
    # Modular Plugins, Project Auto-Setup & Agent-Reach
    # -------------------------------------------------------------------------
    @app.get("/api/plugins")
    def list_plugins() -> dict[str, Any]:
        return {"plugins": state.env.plugin_manager.list_plugins()}

    @app.post("/api/plugins/{name}/toggle")
    def toggle_plugin(
        name: str,
        req: PluginToggleRequest,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        if not state.env.plugin_manager.set_enabled(name, req.enabled):
            raise HTTPException(status_code=404, detail=f"Plugin '{name}' not found")
        return {"status": "ok", "plugin": name, "enabled": req.enabled, "plugins": state.env.plugin_manager.list_plugins()}

    @app.get("/api/project/profile")
    def project_profile() -> dict[str, Any]:
        prof = ProjectAutoConfigurator().scan(state.env.workspace_dir)
        return prof.model_dump()

    @app.post("/api/project/setup")
    def project_setup(
        req: ProjectSetupRequest | None = None,
        x_vortex_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _verify_control_token(x_vortex_token)
        body = req or ProjectSetupRequest()
        return ProjectAutoConfigurator().apply_setup(state.env.workspace_dir, overwrite=body.overwrite)

    @app.post("/api/reach/search")
    def reach_search(req: ReachSearchRequest) -> dict[str, Any]:
        eng = WebReachEngine(state.env.workspace_dir, state.env.plugins_settings.web_reach)
        return eng.web_search(req.query, limit=req.limit)

    @app.post("/api/reach/read")
    def reach_read(req: ReachReadRequest) -> dict[str, Any]:
        eng = WebReachEngine(state.env.workspace_dir, state.env.plugins_settings.web_reach)
        return eng.read_url(req.url)

    @app.get("/api/reach/doctor")
    def reach_doctor() -> dict[str, Any]:
        eng = WebReachEngine(state.env.workspace_dir, state.env.plugins_settings.web_reach)
        return eng.doctor(probe_network=False)

    # -------------------------------------------------------------------------
    # Trajectory Inspector Endpoints
    # -------------------------------------------------------------------------
    @app.get("/api/trajectories")
    def list_trajectories() -> dict[str, Any]:
        files = sorted(state.trajectories_dir.glob("*.traj"), key=lambda p: p.stat().st_mtime, reverse=True)
        items = []
        for f in files[:50]:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                info = data.get("info", {})
                items.append(
                    {
                        "id": f.stem,
                        "filename": f.name,
                        "steps": len(data.get("trajectory", [])),
                        "exit_status": info.get("exit_status"),
                        "mode": info.get("mode", "hybrid"),
                        "submission": info.get("submission"),
                    }
                )
            except Exception:
                continue
        return {"trajectories": items}

    @app.get("/api/trajectories/{traj_id}")
    def get_trajectory(traj_id: str) -> dict[str, Any]:
        path = state.trajectories_dir / f"{traj_id}.traj"
        if not path.exists():
            raise HTTPException(status_code=404, detail="Trajectory not found")
        return json.loads(path.read_text(encoding="utf-8"))

    # -------------------------------------------------------------------------
    # Web UI Dashboard
    # -------------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def index_ui() -> HTMLResponse:
        html_path = PACKAGE_DIR / "inspector" / "index.html"
        if html_path.exists():
            return HTMLResponse(html_path.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>VortexCode Client Port Active</h1>")

    @app.get("/model-center", response_class=HTMLResponse)
    def model_center_ui() -> HTMLResponse:
        html_path = PACKAGE_DIR / "inspector" / "model_center.html"
        if html_path.exists():
            return HTMLResponse(html_path.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>VortexCode AI Model Center</h1>")

    @app.get("/style.css")
    def style_css() -> FileResponse:
        return FileResponse(PACKAGE_DIR / "inspector" / "style.css", media_type="text/css")

    @app.get("/app.js")
    def app_js() -> FileResponse:
        return FileResponse(PACKAGE_DIR / "inspector" / "app.js", media_type="application/javascript")

    @app.get("/model-center.css")
    def model_center_css() -> FileResponse:
        return FileResponse(PACKAGE_DIR / "inspector" / "model_center.css", media_type="text/css")

    @app.get("/model-center.js")
    def model_center_js() -> FileResponse:
        return FileResponse(PACKAGE_DIR / "inspector" / "model_center.js", media_type="application/javascript")

    app.include_router(create_model_center_router())
    app.include_router(create_three_d_router(games3d))

    return app


def run_server(host: str = "127.0.0.1", port: int = 8765, workspace_dir: Path | None = None) -> None:
    app = create_app(workspace_dir=workspace_dir, port=port)
    uvicorn.run(app, host=host, port=port, log_level="info")
