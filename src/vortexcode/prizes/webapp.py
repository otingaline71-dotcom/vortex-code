"""Tiny two-page prize web service exposed through Cloudflare Tunnel.

Flow:
  1. ``GET /`` (coupon page) → redirects to ``/coupon/issue``;
  2. ``/coupon/issue`` creates a one-time coupon bound to the device cookie;
  3. ``/win`` validates the coupon/device, issues the prize key and blocks the
     device from receiving more coupons;
  4. ``POST /api/prize/verify`` and ``POST /api/prize/activate`` let the app
     check the key and consume it atomically (each key works only once).
"""

from __future__ import annotations

import argparse
import hashlib
import secrets
import time
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from . import store
from .templates import render_coupon_page, render_error_page, render_win_page

DEVICE_COOKIE = "prize_device"
DEVICE_COOKIE_MAX_AGE = 60 * 60 * 24 * 30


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


def _fingerprint(request: Request) -> str:
    ua = request.headers.get("user-agent", "")
    lang = request.headers.get("accept-language", "")
    return hashlib.sha256(f"{ua}|{lang}".encode("utf-8", errors="replace")).hexdigest()


def _resolve_device(request: Request) -> dict[str, Any]:
    cookie_id = (request.cookies.get(DEVICE_COOKIE) or "").strip()
    fingerprint = _fingerprint(request)
    device = store.get_device(cookie_id) if cookie_id else None
    if device is None:
        existing = store.get_device_by_fingerprint(fingerprint)
        if existing is not None:
            device = existing
        else:
            device = store.create_device(f"dev_{secrets.token_urlsafe(18)}", fingerprint)
    else:
        if fingerprint and not str(device.get("fingerprint") or "").strip():
            device = store.create_device(str(device["id"]), fingerprint)
        store.touch_device(str(device["id"]))
    return device


def _set_device_cookie(response: Response, device_id: str) -> Response:
    response.set_cookie(
        DEVICE_COOKIE,
        device_id,
        max_age=DEVICE_COOKIE_MAX_AGE,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    return response


def _blocked_response(device_id: str, reason: str, status_code: int = 403) -> Response:
    response = HTMLResponse(
        render_error_page(reason, title="Устройство заблокировано"),
        status_code=status_code,
    )
    _set_device_cookie(response, device_id)
    return response


def _valid_hash(value: str) -> str:
    clean = (value or "").strip().lower()
    if len(clean) != 64 or any(ch not in "0123456789abcdef" for ch in clean):
        return ""
    return clean


def create_prizes_app() -> FastAPI:
    app = FastAPI(
        title="Аарон АИ — призовая страница",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(_SecurityHeaders)

    @app.get("/", response_class=HTMLResponse)
    def coupon_page(request: Request) -> Response:
        device = _resolve_device(request)
        blocked, reason = store.device_blocked(device)
        if blocked:
            return _blocked_response(str(device["id"]), reason)
        response = HTMLResponse(render_coupon_page())
        _set_device_cookie(response, str(device["id"]))
        return response

    @app.get("/coupon")
    def coupon_alias(request: Request) -> Response:
        device = _resolve_device(request)
        blocked, reason = store.device_blocked(device)
        if blocked:
            return _blocked_response(str(device["id"]), reason)
        response = RedirectResponse("/", status_code=303)
        _set_device_cookie(response, str(device["id"]))
        return response

    @app.get("/coupon/issue")
    def issue_coupon(request: Request) -> Response:
        device = _resolve_device(request)
        device_id = str(device["id"])
        blocked, reason = store.device_blocked(device)
        if blocked:
            return _blocked_response(device_id, reason)
        gate = store.register_coupon_for_device(device_id)
        if not gate.get("allowed"):
            return _blocked_response(device_id, str(gate.get("reason") or "Устройство заблокировано."))
        try:
            coupon_id = store.create_coupon(device_id=device_id)
        except Exception:
            response = HTMLResponse(
                render_error_page("Не удалось сформировать купон. Попробуйте ещё раз чуть позже."),
                status_code=503,
            )
            _set_device_cookie(response, device_id)
            return response
        response = RedirectResponse(f"/win?coupon={coupon_id}", status_code=303)
        _set_device_cookie(response, device_id)
        return response

    @app.get("/win", response_class=HTMLResponse)
    def win_page(request: Request, coupon: str = Query(default="")) -> Response:
        device = _resolve_device(request)
        device_id = str(device["id"])
        blocked, reason = store.device_blocked(device)
        if blocked:
            return _blocked_response(device_id, reason)
        claim = store.claim_coupon(coupon, device_id=device_id)
        if not claim.get("ok"):
            response = HTMLResponse(
                render_error_page(str(claim.get("error") or "Купон недействителен.")),
                status_code=410,
            )
            _set_device_cookie(response, device_id)
            return response
        try:
            key = _pick_prize_key()
            store.record_issued_key(key, coupon_id=coupon)
            store.mark_device_key_issued(device_id)
        except Exception:
            response = HTMLResponse(
                render_error_page("Призовой ключ временно недоступен. Получите новый купон позже."),
                status_code=503,
            )
            _set_device_cookie(response, device_id)
            return response
        response = HTMLResponse(render_win_page(key, coupon_id=coupon))
        _set_device_cookie(response, device_id)
        return response

    @app.post("/api/prize/verify")
    def verify_prize_key(req: VerifyRequest) -> JSONResponse:
        clean = _valid_hash(req.hash)
        if not clean:
            return JSONResponse({"issued": False, "activated": False, "error": "invalid hash"}, status_code=400)
        store.ensure_schema()
        with store._LOCK:  # noqa: SLF001 - shared SQLite store
            con = store._connect(create=False)  # noqa: SLF001
            if con is None:
                return JSONResponse({"issued": False, "activated": False})
            try:
                row = con.execute(
                    "SELECT activated_at, expires_at FROM issued_keys WHERE key_hash = ? LIMIT 1", (clean,)
                ).fetchone()
            except Exception:
                return JSONResponse({"issued": False, "activated": False, "expires_at": 0.0, "expired": False})
            finally:
                con.close()
        expires_at = float(row["expires_at"] or 0.0) if row is not None else 0.0
        return JSONResponse(
            {
                "issued": row is not None,
                "activated": bool(row is not None and row["activated_at"] is not None),
                "expires_at": expires_at,
                "expired": bool(expires_at and time.time() >= expires_at),
                "valid_days": store.prize_valid_days(),
            }
        )

    @app.post("/api/prize/activate")
    def activate_prize_key(req: VerifyRequest) -> JSONResponse:
        clean = _valid_hash(req.hash)
        if not clean:
            return JSONResponse(
                {"ok": False, "issued": False, "already_used": False, "error": "invalid hash"},
                status_code=400,
            )
        store.ensure_schema()
        now = time.time()
        with store._LOCK:  # noqa: SLF001 - shared SQLite store
            con = store._connect(create=True)  # noqa: SLF001
            if con is None:
                return JSONResponse(
                    {"ok": False, "issued": False, "already_used": False, "error": "store unavailable"}
                )
            try:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute(
                    "SELECT activated_at, expires_at FROM issued_keys WHERE key_hash = ? LIMIT 1", (clean,)
                ).fetchone()
                if row is None:
                    con.execute("ROLLBACK")
                    return JSONResponse(
                        {"ok": False, "issued": False, "already_used": False, "error": "key not issued"}
                    )
                if row["activated_at"] is not None:
                    con.execute("ROLLBACK")
                    return JSONResponse(
                        {
                            "ok": False,
                            "issued": True,
                            "already_used": True,
                            "expires_at": float(row["expires_at"] or 0.0),
                            "error": "key already used",
                        }
                    )
                expires_at = now + store.prize_valid_seconds()
                con.execute(
                    "UPDATE issued_keys SET activated_at = ?, expires_at = ? WHERE key_hash = ? AND activated_at IS NULL",
                    (now, expires_at, clean),
                )
                con.execute("COMMIT")
                return JSONResponse(
                    {
                        "ok": True,
                        "issued": True,
                        "already_used": False,
                        "expires_at": expires_at,
                        "valid_days": store.prize_valid_days(),
                    }
                )
            except Exception:
                try:
                    con.execute("ROLLBACK")
                except Exception:
                    pass
                return JSONResponse(
                    {"ok": False, "issued": False, "already_used": False, "error": "store error"}
                )
            finally:
                con.close()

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
