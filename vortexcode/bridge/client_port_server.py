"""
VortexCode Client Port Listener Server (FastAPI + Uvicorn).

Listens on a configurable local port (default: 8765) to:
1. Accept incoming Agent Task Requests (SWE / OpenCode / EnIGMA Cybersecurity / Vuln Audit)
2. Accept File, Image, Binary, Archive, and URL Attachments
3. Register & Bridge Google Colab Local LLM GPU Tunnels (or Reverse-Poll Workers)
4. Expose an OpenAI-compatible `/v1/chat/completions` local proxy endpoint
5. Serve the Interactive Web UI & Trajectory Inspector
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import uvicorn
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from vortexcode import CONFIG_DIR, PACKAGE_DIR, REPO_ROOT, __version__
from vortexcode.agent.agents import DefaultAgent, DefaultAgentConfig
from vortexcode.agent.hooks.abstract import CallbackAgentHook
from vortexcode.agent.problem_statement import (
    CyberTargetStatement,
    MultimodalAttachmentStatement,
    TextProblemStatement,
)
from vortexcode.bridge.colab_connector import ColabBridgeManager
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv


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
    mode: Literal["coder", "swe", "cybersec", "audit", "hybrid"] = "hybrid"
    workspace_dir: str | None = None
    attachments: list[str] = Field(default_factory=list)
    inline_attachments: list[dict[str, str]] = Field(default_factory=list)
    colab_url: str | None = None
    model_name: str | None = None
    max_steps: int = 15


class VortexRuntimeState:
    def __init__(self, workspace_dir: Path | None = None, port: int = 8765):
        self.workspace_dir = (workspace_dir or REPO_ROOT).resolve()
        self.port = port
        self.colab = ColabBridgeManager()
        self.env = VortexEnv(EnvironmentConfig(workspace_dir=self.workspace_dir))
        self.env.start()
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
        return cfg


def create_app(workspace_dir: Path | None = None, port: int = 8765) -> FastAPI:
    state = VortexRuntimeState(workspace_dir=workspace_dir, port=port)

    app = FastAPI(
        title="VortexCode Agent Harness & Colab Bridge API",
        version=__version__,
        description="Local Client Port Server for OpenCode SWE + EnIGMA Cybersecurity Agent Harness with Google Colab LLM Bridge & Multimodal Attachments.",
    )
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
        }

    # -------------------------------------------------------------------------
    # Google Colab Bridge & OpenAI Proxy Endpoints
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

    @app.post("/v1/chat/completions")
    @app.post("/api/colab/completions")
    def proxy_chat_completions(payload: dict[str, Any]) -> dict[str, Any]:
        return state.colab.forward_chat_completion(payload)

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

        # Process inline base64 attachments
        for item in req.inline_attachments:
            fname = item.get("filename") or "uploaded_file"
            b64 = item.get("base64_content") or ""
            if b64:
                try:
                    state.env.attachments.attach_base64(fname, b64)
                except Exception:
                    pass

        # Process file/URL attachments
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

    @app.get("/style.css")
    def style_css() -> FileResponse:
        return FileResponse(PACKAGE_DIR / "inspector" / "style.css", media_type="text/css")

    @app.get("/app.js")
    def app_js() -> FileResponse:
        return FileResponse(PACKAGE_DIR / "inspector" / "app.js", media_type="application/javascript")

    return app


def run_server(host: str = "127.0.0.1", port: int = 8765, workspace_dir: Path | None = None) -> None:
    app = create_app(workspace_dir=workspace_dir, port=port)
    uvicorn.run(app, host=host, port=port, log_level="info")
