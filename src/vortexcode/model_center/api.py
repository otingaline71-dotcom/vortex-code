"""FastAPI router for the AI Model Center (mounted on the Client Port server)."""

from __future__ import annotations

import base64
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from .center import AIModelCenter, get_center
from .colab import ColabError, ColabNotAuthenticated, ColabNotInstalled, ColabUnsupported
from .downloader import DownloadError


class InstallRecommendedRequest(BaseModel):
    category: str = "best_coding"


class DownloadRequest(BaseModel):
    model_id: str
    quant: str | None = None


class ModelIdRequest(BaseModel):
    model_id: str


class LaunchLocalRequest(BaseModel):
    model_id: str
    test: bool = True


class LocalStopRequest(BaseModel):
    model_id: str


class CloudKeyRequest(BaseModel):
    provider: str
    key: str


class CloudCheckRequest(BaseModel):
    provider: str
    key: str | None = None


class CloudConnectRequest(BaseModel):
    node_id: str


class CustomProviderRequest(BaseModel):
    name: str
    base_url: str
    model: str
    api_key: str = ""
    context_window: int = 32768
    max_tokens: int = 4096


class ModelSelectRequest(BaseModel):
    model_id: str


class PrizeKeyRequest(BaseModel):
    key: str


class MCPCallRequest(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class CustomProviderKeyRequest(BaseModel):
    key: str


class ColabLaunchRequest(BaseModel):
    model_id: str
    quant: str | None = None
    session_name: str | None = None


class ColabAuthCodeRequest(BaseModel):
    code: str


class ColabAuthWaitRequest(BaseModel):
    timeout_seconds: float = 180.0


class ColabSessionRequest(BaseModel):
    session: str


class NotebookImportRequest(BaseModel):
    path: str | None = None
    content_base64: str | None = None
    filename: str | None = None
    name: str | None = None
    run_mode: str = "local"


class NotebookSettingsRequest(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)


class NotebookRenameRequest(BaseModel):
    name: str


class NotebookLaunchRequest(BaseModel):
    confirmation: str | None = None
    session: str | None = None


class NotebookConnectRequest(BaseModel):
    notebook_id: str


class ChatRequest(BaseModel):
    messages: list[dict[str, Any]]
    model_id: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None


class SettingsRequest(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)


def _require_token(x_vortex_token: str | None = Header(default=None)) -> None:
    expected = os.environ.get("VORTEX_CONTROL_TOKEN", "").strip()
    if expected and (x_vortex_token or "").strip() != expected:
        raise HTTPException(status_code=401, detail="Неверный или отсутствующий X-Vortex-Token.")


def _safe(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except (ColabNotInstalled, ColabUnsupported, ColabNotAuthenticated) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, DownloadError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ColabError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"{exc.__class__.__name__}: {exc}") from exc


def create_model_center_router(center: AIModelCenter | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/model-center", tags=["ai-model-center"], dependencies=[Depends(_require_token)])

    def c() -> AIModelCenter:
        return center or get_center()

    @router.get("/state")
    def state() -> dict[str, Any]:
        return _safe(lambda: c().state())

    @router.get("/hardware")
    def hardware(refresh: bool = False) -> dict[str, Any]:
        return _safe(lambda: c().hardware_profile(refresh=refresh).to_dict())

    @router.get("/recommendations")
    def recommendations() -> dict[str, Any]:
        return _safe(lambda: c().recommendations())

    @router.get("/catalog")
    def catalog() -> dict[str, Any]:
        return _safe(lambda: {"catalog": c().state().get("catalog", [])})

    @router.post("/install-recommended")
    def install_recommended(req: InstallRecommendedRequest) -> dict[str, Any]:
        return _safe(lambda: c().install_recommended(req.category))

    @router.post("/download")
    def download(req: DownloadRequest) -> dict[str, Any]:
        return _safe(lambda: c().download_model(req.model_id, req.quant))

    @router.post("/downloads/{task_id}/pause")
    def pause_download(task_id: str) -> dict[str, Any]:
        return _safe(lambda: {"ok": c().pause_download(task_id)})

    @router.post("/downloads/{task_id}/resume")
    def resume_download(task_id: str) -> dict[str, Any]:
        return _safe(lambda: {"ok": c().resume_download(task_id)})

    @router.post("/downloads/{task_id}/cancel")
    def cancel_download(task_id: str) -> dict[str, Any]:
        return _safe(lambda: {"ok": c().cancel_download(task_id)})

    @router.post("/downloads/{task_id}/retry")
    def retry_download(task_id: str) -> dict[str, Any]:
        return _safe(lambda: {"ok": c().retry_download(task_id)})

    @router.delete("/downloads/{task_id}")
    def forget_download(task_id: str) -> dict[str, Any]:
        return _safe(lambda: {"ok": c().forget_download(task_id)})

    @router.get("/downloads")
    def downloads() -> dict[str, Any]:
        return _safe(lambda: {"downloads": c().downloads()})

    @router.get("/registry")
    def registry() -> dict[str, Any]:
        return _safe(lambda: {"summary": c().registry.summary(), "models": c().registry_models()})

    @router.get("/models/selectable")
    def selectable_models() -> dict[str, Any]:
        def build() -> dict[str, Any]:
            center = c()
            active = center.registry.active_model_id
            models = []
            for model in center.registry.list():
                public = model.public_dict()
                public["selectable"] = model.status in ("ready", "running")
                public["active"] = model.id == active
                models.append(public)
            current = center.registry.get_active()
            return {
                "active_model_id": active,
                "current": current.public_dict() if current else None,
                "models": models,
            }

        return _safe(build)

    @router.get("/models/current")
    def current_model() -> dict[str, Any]:
        def build() -> dict[str, Any]:
            model = c().registry.get_active()
            return {"active_model_id": model.id if model else "", "model": model.public_dict() if model else None}

        return _safe(build)

    @router.post("/models/select")
    def select_model(req: ModelSelectRequest) -> dict[str, Any]:
        return _safe(lambda: c().set_active_model(req.model_id))

    @router.post("/models/{model_id:path}/activate")
    def activate(model_id: str) -> dict[str, Any]:
        return _safe(lambda: c().set_active_model(model_id))

    @router.post("/models/{model_id:path}/test")
    def test_model(model_id: str) -> dict[str, Any]:
        job = _safe(lambda: c().test_model(model_id))
        return {"ok": True, "job": job.to_dict()}

    @router.delete("/models/{model_id:path}")
    def remove_model(model_id: str, delete_files: bool = True) -> dict[str, Any]:
        return _safe(lambda: c().remove_model(model_id, delete_files=delete_files))

    @router.post("/local/launch")
    def launch_local(req: LaunchLocalRequest) -> dict[str, Any]:
        job = _safe(lambda: c().launch_local(req.model_id, test=req.test))
        return {"ok": True, "job": job.to_dict()}

    @router.post("/local/stop")
    def stop_local(req: LocalStopRequest) -> dict[str, Any]:
        return _safe(lambda: c().stop_local(req.model_id))

    @router.post("/local/stop-all")
    def stop_all_local() -> dict[str, Any]:
        return _safe(lambda: c().stop_all_local())

    @router.post("/runtime/install")
    def install_runtime() -> dict[str, Any]:
        job = _safe(lambda: c().install_runtime())
        return {"ok": True, "job": job.to_dict()}

    @router.get("/cloud/providers")
    def cloud_providers() -> dict[str, Any]:
        return _safe(lambda: {"providers": c().cloud_providers(), "quota": c().cloud.quota_state(), "key_backend": c().key_manager.backend})

    @router.post("/cloud/key")
    def save_cloud_key(req: CloudKeyRequest) -> dict[str, Any]:
        return _safe(lambda: c().save_cloud_key(req.provider, req.key))

    @router.delete("/cloud/key")
    def delete_cloud_key(provider: str = Query(...)) -> dict[str, Any]:
        return _safe(lambda: c().delete_cloud_key(provider))

    @router.post("/cloud/check")
    def check_cloud(req: CloudCheckRequest) -> dict[str, Any]:
        return _safe(lambda: c().check_cloud_provider(req.provider, req.key))

    @router.post("/cloud/connect")
    def connect_cloud(req: CloudConnectRequest) -> dict[str, Any]:
        return _safe(lambda: c().connect_cloud_model(req.node_id))

    @router.post("/cloud/refresh")
    def refresh_cloud() -> dict[str, Any]:
        return _safe(lambda: c().refresh_cloud_catalog())

    @router.get("/cloud/custom")
    def custom_providers() -> dict[str, Any]:
        return _safe(lambda: {"providers": c().custom_providers()})

    @router.post("/cloud/custom")
    def add_custom_provider(req: CustomProviderRequest) -> dict[str, Any]:
        return _safe(lambda: c().add_custom_provider(req.name, req.base_url, req.model, req.api_key, req.context_window, req.max_tokens))

    @router.delete("/cloud/custom/{provider_id}")
    def remove_custom_provider(provider_id: str) -> dict[str, Any]:
        return _safe(lambda: c().remove_custom_provider(provider_id))

    @router.post("/cloud/custom/{provider_id}/key")
    def set_custom_provider_key(provider_id: str, req: CustomProviderKeyRequest) -> dict[str, Any]:
        return _safe(lambda: c().set_custom_provider_key(provider_id, req.key))

    @router.post("/cloud/custom/{provider_id}/test")
    def test_custom_provider(provider_id: str) -> dict[str, Any]:
        return _safe(lambda: c().test_custom_provider(provider_id))

    @router.post("/cloud/custom/{provider_id}/connect")
    def connect_custom_provider(provider_id: str) -> dict[str, Any]:
        return _safe(lambda: c().connect_custom_provider(provider_id))

    @router.get("/aaron/state")
    def aaron_state() -> dict[str, Any]:
        return _safe(lambda: {"aaron": c().aaron_state()})

    @router.post("/prize-key")
    def activate_prize_key(req: PrizeKeyRequest) -> dict[str, Any]:
        return _safe(lambda: c().activate_prize_key(req.key))

    @router.get("/mcp/status")
    def mcp_status() -> dict[str, Any]:
        return _safe(lambda: c().mcp_status())

    @router.post("/mcp/activate")
    def mcp_activate() -> dict[str, Any]:
        return _safe(lambda: c().mcp_activate())

    @router.post("/mcp/call")
    def mcp_call(req: MCPCallRequest) -> dict[str, Any]:
        return _safe(lambda: c().mcp_call_tool(req.name, req.arguments))

    @router.get("/colab/status")
    def colab_status() -> dict[str, Any]:
        return _safe(lambda: c().colab_status(check_auth=False))

    @router.post("/colab/install")
    def colab_install() -> dict[str, Any]:
        job = _safe(lambda: c().colab_install())
        return {"ok": True, "job": job.to_dict()}

    @router.post("/colab/auth/start")
    def colab_auth_start() -> dict[str, Any]:
        return _safe(lambda: c().colab_auth_start())

    @router.post("/colab/auth/code")
    def colab_auth_code(req: ColabAuthCodeRequest) -> dict[str, Any]:
        return _safe(lambda: c().colab_auth_code(req.code))

    @router.post("/colab/auth/wait")
    def colab_auth_wait(req: ColabAuthWaitRequest) -> dict[str, Any]:
        return _safe(lambda: c().colab_auth_wait(req.timeout_seconds))

    @router.get("/colab/auth/status")
    def colab_auth_status() -> dict[str, Any]:
        return _safe(lambda: c().colab_auth_status(check=True))

    @router.post("/colab/logout")
    def colab_logout() -> dict[str, Any]:
        return _safe(lambda: c().colab_logout())

    @router.get("/colab/catalog")
    def colab_catalog() -> dict[str, Any]:
        return _safe(lambda: c().colab_catalog())

    @router.post("/colab/launch")
    def colab_launch(req: ColabLaunchRequest) -> dict[str, Any]:
        job = _safe(lambda: c().colab_launch(req.model_id, req.quant, req.session_name))
        return {"ok": True, "job": job.to_dict()}

    @router.get("/colab/sessions")
    def colab_sessions(refresh: bool = True) -> dict[str, Any]:
        return _safe(lambda: {"sessions": c().colab_sessions(refresh=refresh), "status": c().colab_status(check_auth=False)})

    @router.post("/colab/stop")
    def colab_stop(req: ColabSessionRequest) -> dict[str, Any]:
        return _safe(lambda: c().colab_stop(req.session))

    @router.post("/colab/restart-kernel")
    def colab_restart(req: ColabSessionRequest) -> dict[str, Any]:
        return _safe(lambda: c().colab_restart_kernel(req.session))

    @router.post("/colab/logs")
    def colab_logs(req: ColabSessionRequest) -> dict[str, Any]:
        return _safe(lambda: c().colab_logs(req.session))

    @router.get("/colab/notebook")
    def colab_notebook(session: str = Query(...)) -> dict[str, Any]:
        return _safe(lambda: c().colab_notebook(session))

    @router.post("/colab/usage")
    def colab_usage(req: ColabSessionRequest | None = None) -> dict[str, Any]:
        session = req.session if req else None
        return _safe(lambda: c().colab_usage(session))

    @router.post("/colab/recover")
    def colab_recover() -> dict[str, Any]:
        return _safe(lambda: c().colab_recover())

    @router.get("/notebooks")
    def notebooks() -> dict[str, Any]:
        return _safe(lambda: c().notebooks_state())

    @router.post("/notebooks/import")
    def notebook_import(req: NotebookImportRequest) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            if req.content_base64:
                encoded = req.content_base64.split(",", 1)[-1]
                try:
                    data = base64.b64decode(encoded, validate=True)
                except Exception as exc:
                    raise ValueError(f"Некорректный base64: {exc}") from exc
                if len(data) > 64 * 1024 * 1024:
                    raise ValueError("Notebook больше 64 МБ.")
                filename = (req.filename or "notebook.ipynb").strip()
                if not filename.lower().endswith(".ipynb"):
                    raise ValueError("Файл должен иметь расширение .ipynb.")
                inbox = Path(tempfile.mkdtemp(prefix="vortex-nb-", dir=str(Path(c().notebooks.base_dir))))
                path = inbox / Path(filename).name
                path.write_bytes(data)
                record = c().notebook_import(str(path), name=req.name or req.filename, run_mode=req.run_mode)
                return record
            if not req.path:
                raise ValueError("Укажите path или content_base64.")
            return c().notebook_import(req.path, name=req.name, run_mode=req.run_mode)

        return _safe(run)

    @router.post("/notebooks/{notebook_id}/analyze")
    def notebook_analyze(notebook_id: str) -> dict[str, Any]:
        return _safe(lambda: c().notebooks.analyze(notebook_id))

    @router.post("/notebooks/{notebook_id}/settings")
    def notebook_settings(notebook_id: str, req: NotebookSettingsRequest) -> dict[str, Any]:
        record = _safe(lambda: c().notebooks.update_settings(notebook_id, req.settings))
        return {"ok": True, "notebook": record.public_dict()}

    @router.post("/notebooks/{notebook_id}/rename")
    def notebook_rename(notebook_id: str, req: NotebookRenameRequest) -> dict[str, Any]:
        record = _safe(lambda: c().notebooks.rename(notebook_id, req.name))
        return {"ok": True, "notebook": record.public_dict()}

    @router.post("/notebooks/{notebook_id}/duplicate")
    def notebook_duplicate(notebook_id: str) -> dict[str, Any]:
        record = _safe(lambda: c().notebooks.duplicate(notebook_id))
        return {"ok": True, "notebook": record.public_dict()}

    @router.delete("/notebooks/{notebook_id}")
    def notebook_remove(notebook_id: str) -> dict[str, Any]:
        return _safe(lambda: {"ok": c().notebooks.remove(notebook_id)})

    @router.post("/notebooks/{notebook_id}/confirm")
    def notebook_confirm(notebook_id: str) -> dict[str, Any]:
        return _safe(lambda: c().notebook_confirm(notebook_id))

    @router.post("/notebooks/{notebook_id}/launch")
    def notebook_launch(notebook_id: str, req: NotebookLaunchRequest) -> dict[str, Any]:
        return _safe(lambda: c().notebook_launch(notebook_id, req.confirmation))

    @router.post("/notebooks/{notebook_id}/stop")
    def notebook_stop(notebook_id: str) -> dict[str, Any]:
        return _safe(lambda: {"ok": c().notebooks.stop(notebook_id)})

    @router.get("/notebooks/{notebook_id}/logs")
    def notebook_logs(notebook_id: str, tail: int = 200) -> dict[str, Any]:
        return _safe(lambda: {"logs": c().notebooks.logs(notebook_id, tail=tail)})

    @router.get("/notebooks/{notebook_id}/results")
    def notebook_results(notebook_id: str) -> dict[str, Any]:
        return _safe(lambda: c().notebooks.results(notebook_id))

    @router.post("/notebooks/{notebook_id}/connect")
    def notebook_connect(notebook_id: str) -> dict[str, Any]:
        return _safe(lambda: c().notebook_connect(notebook_id))

    @router.get("/jobs")
    def jobs(limit: int = 50) -> dict[str, Any]:
        return _safe(lambda: {"jobs": c().jobs(limit)})

    @router.get("/jobs/{job_id}")
    def job(job_id: str) -> dict[str, Any]:
        result = _safe(lambda: c().get_job(job_id))
        if result is None:
            raise HTTPException(status_code=404, detail="Job не найден.")
        return result

    @router.get("/events")
    def events(limit: int = 100) -> dict[str, Any]:
        return _safe(lambda: {"events": c().events(limit)})

    @router.get("/settings")
    def settings() -> dict[str, Any]:
        return _safe(lambda: c().settings_state())

    @router.put("/settings")
    def update_settings(req: SettingsRequest) -> dict[str, Any]:
        return _safe(lambda: c().update_settings(req.settings))

    @router.get("/tests")
    def tests(limit: int = 100) -> dict[str, Any]:
        return _safe(lambda: {"history": c().tester.history(limit)})

    @router.post("/chat")
    def chat(req: ChatRequest) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if req.temperature is not None:
            params["temperature"] = req.temperature
        if req.max_tokens is not None:
            params["max_tokens"] = req.max_tokens
        return _safe(lambda: c().chat(req.messages, model_id=req.model_id, **params))

    @router.post("/recover")
    def recover() -> dict[str, Any]:
        def run() -> dict[str, Any]:
            colab = c().colab_recover()
            c().registry.reset_runtime_states()
            return {"colab": colab, "registry": c().registry.summary(), "backends": c().backend_status(refresh=True)}
        return _safe(run)

    return router
