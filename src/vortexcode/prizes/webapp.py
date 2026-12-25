"""Tiny two-page prize web service exposed through Cloudflare Tunnel.

Flow:
  1. ``GET /`` (coupon page) → redirects to ``/coupon/issue``;
  2. ``/coupon/issue`` creates a one-time coupon and redirects to ``/win``;
  3. ``/win`` validates the coupon, issues the branded prize key and records
     its digest in the prize database.
  4. ``POST /api/prize/verify`` lets the app verify a key from another host.
"""

from __future__ import annotations

import argparse
import secrets
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from . import store
from .templates import render_coupon_page, render_error_page, render_win_page


class _SecurityHeaders:
    """ASGI middleware adding strict no-store / CSP headers."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                existing = {k.lower() for k, _ in headers}
                additions = {
                    b"cache-control": b"no-store, no-cache, must-revalidate, max-age=0",
                    b"pragma": b"no-cache",
                    b"referrer-policy": b"no-referrer",
                    b"x-content-type-options": b"nosniff",
                    b"x-frame-options": b"DENY",
                    b"permissions-policy": b"geolocation=(), microphone=(), camera=()",
                    b"content-security-policy": (
                        b"default-src 'none'; style-src 'unsafe-inline'; "
                        b"script-src 'unsafe-inline'; img-src 'none'; base-uri 'none'; "
                        b"form-action 'self'; frame-ancestors 'none'"
                    ),
                }
                for key, value in additions.items():
                    if key not in existing:
                        headers.append((key, value))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


class VerifyRequest(BaseModel):
    hash: str


def _pick_prize_key() -> str:
    keys = store.read_prize_keys()
    if not keys:
        raise RuntimeError("Источник призового ключа не настроен.")
    return keys[0] if len(keys) == 1 else secrets.choice(keys)


def create_prizes_app() -> FastAPI:
    app = FastAPI(
        title="Аарон АИ — призовая страница",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(_SecurityHeaders)

    @app.get("/", response_class=HTMLResponse)
    def coupon_page() -> HTMLResponse:
        return HTMLResponse(render_coupon_page())

    @app.get("/coupon")
    def coupon_alias() -> RedirectResponse:
        return RedirectResponse("/", status_code=303)

    @app.get("/coupon/issue")
    def issue_coupon() -> Response:
        try:
            coupon_id = store.create_coupon()
        except Exception:
            return HTMLResponse(
                render_error_page("Не удалось сформировать купон. Попробуйте ещё раз чуть позже."),
                status_code=503,
            )
        return RedirectResponse(f"/win?coupon={coupon_id}", status_code=303)

    @app.get("/win", response_class=HTMLResponse)
    def win_page(coupon: str = Query(default="")) -> HTMLResponse:
        claim = store.claim_coupon(coupon)
        if not claim.get("ok"):
            return HTMLResponse(
                render_error_page(str(claim.get("error") or "Купон недействителен.")),
                status_code=410,
            )
        try:
            key = _pick_prize_key()
            store.record_issued_key(key, coupon_id=coupon)
        except Exception:
            return HTMLResponse(
                render_error_page("Призовой ключ временно недоступен. Получите новый купон позже."),
                status_code=503,
            )
        return HTMLResponse(render_win_page(key, coupon_id=coupon))

    @app.post("/api/prize/verify")
    def verify_prize_key(req: VerifyRequest) -> JSONResponse:
        clean = (req.hash or "").strip().lower()
        if len(clean) != 64 or any(ch not in "0123456789abcdef" for ch in clean):
            return JSONResponse({"issued": False, "error": "invalid hash"}, status_code=400)
        with store._LOCK:  # noqa: SLF001 - shared SQLite store
            con = store._connect(create=False)  # noqa: SLF001
            if con is None:
                return JSONResponse({"issued": False})
            try:
                row = con.execute(
                    "SELECT 1 FROM issued_keys WHERE key_hash = ? LIMIT 1", (clean,)
                ).fetchone()
            except Exception:
                return JSONResponse({"issued": False})
            finally:
                con.close()
        return JSONResponse({"issued": row is not None})

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse({"ok": True, "service": "prizes"})

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Аарон АИ — сервис выдачи призовых ключей")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args(argv)
    import uvicorn

    app = create_prizes_app()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
