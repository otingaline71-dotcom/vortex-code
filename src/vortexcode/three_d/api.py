"""FastAPI routes and web editor for VortexCode 3D Studio."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from .builder import generate_scene_with_ai
from .manager import ASSETS_DIR, ThreeDError, ThreeDGameManager, ThreeDGameNotFound, ENGINE_JS_NAME


class Create3DGameRequest(BaseModel):
    name: str = "Моя 3D-игра"
    description: str = ""
    prompt: str = ""
    scene: dict[str, Any] | None = None
    html: str | None = None
    scene_overrides: dict[str, Any] | None = None


class Update3DGameRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    scene: dict[str, Any] | None = None


def _record_payload(manager: ThreeDGameManager, record: Any) -> dict[str, Any]:
    payload = record.model_dump()
    payload["play_url"] = f"/3d/games/{record.slug}/play"
    payload["path"] = str(manager.root / record.slug)
    return payload


def create_three_d_router(manager: ThreeDGameManager) -> APIRouter:
    router = APIRouter(tags=["three-d"])

    @router.get("/api/3d/games")
    def three_d_games() -> dict[str, Any]:
        return {"games": manager.list_games(), "games_root": str(manager.root)}

    @router.post("/api/3d/games")
    def three_d_create(req: Create3DGameRequest) -> dict[str, Any]:
        try:
            scene = req.scene
            if scene is None and req.html is None:
                scene = generate_scene_with_ai(
                    req.prompt or req.description or req.name,
                    title=req.name,
                )
            record = manager.create_game(
                req.name,
                description=req.description,
                prompt=req.prompt,
                scene=scene,
                html=req.html,
                scene_overrides=req.scene_overrides,
            )
        except ThreeDError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _record_payload(manager, record)

    @router.get("/api/3d/games/{slug}")
    def three_d_get(slug: str) -> dict[str, Any]:
        try:
            record = manager.get_record(slug)
        except ThreeDGameNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ThreeDError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _record_payload(manager, record)

    @router.put("/api/3d/games/{slug}")
    def three_d_update(slug: str, req: Update3DGameRequest) -> dict[str, Any]:
        try:
            record = manager.update_game(
                slug,
                name=req.name,
                description=req.description,
                scene_data=req.scene,
            )
        except ThreeDGameNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ThreeDError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _record_payload(manager, record)

    @router.delete("/api/3d/games/{slug}")
    def three_d_delete(slug: str) -> dict[str, Any]:
        try:
            removed = manager.delete_game(slug)
        except ThreeDGameNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail=f"3D-игра не найдена: {slug}")
        return {"ok": True, "slug": slug}

    @router.get("/3d", response_class=HTMLResponse)
    def three_d_editor() -> HTMLResponse:
        editor = ASSETS_DIR / "editor.html"
        if editor.is_file():
            return HTMLResponse(editor.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>VortexCode 3D Studio</h1>")

    @router.get("/3d/games/{slug}/play", response_class=HTMLResponse)
    def three_d_play(slug: str) -> HTMLResponse:
        try:
            html_path = manager.game_html_path(slug)
        except ThreeDGameNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ThreeDError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @router.get("/3d/games/{slug}/engine3d.js")
    def three_d_engine(slug: str) -> FileResponse:
        try:
            manager.get_record(slug)
            engine_path = manager.root / slug / ENGINE_JS_NAME
        except (ThreeDGameNotFound, OSError) as exc:
            raise HTTPException(status_code=404, detail="3D-игра не найдена") from exc
        if not engine_path.is_file():
            engine_path = ASSETS_DIR / ENGINE_JS_NAME
        return FileResponse(engine_path, media_type="application/javascript")

    @router.get("/3d/games/{slug}/game.json")
    def three_d_manifest(slug: str) -> FileResponse:
        try:
            manager.get_record(slug)
            manifest = Path(manager.root / slug / "game.json")
        except ThreeDGameNotFound as exc:
            raise HTTPException(status_code=404, detail="3D-игра не найдена") from exc
        if not manifest.is_file():
            raise HTTPException(status_code=404, detail="game.json не найден")
        return FileResponse(manifest, media_type="application/json")

    return router
