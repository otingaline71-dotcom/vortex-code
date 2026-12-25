"""«Аарон АИ» model integration, prize-key validation and MCP activation."""

from __future__ import annotations

import time
from typing import Any

from vortexcode.bridge.free_llm_router import mask_api_key

from .branding import (
    AARON_CONTEXT_WINDOW,
    AARON_GATEWAY_URL,
    AARON_KEY_ALIAS,
    AARON_KEY_ENV,
    AARON_MAX_TOKENS,
    AARON_MODEL_ID,
    AARON_UPSTREAM_MODEL,
    BRAND_NAME,
    sanitize_brand_text,
)


def ensure_aaron_model(center: Any) -> Any:
    """Register/update the branded «Аарон АИ» model in the registry."""

    from vortexcode.model_center.registry import RegisteredModel

    existing = center.registry.get(AARON_MODEL_ID)
    status = existing.status if existing is not None else "installed"
    availability = existing.availability if existing is not None else "unknown"
    error = existing.error if existing is not None else ""
    last_test = {
        "ok": True,
        "brand": BRAND_NAME,
        "checked_at": float((existing.last_test or {}).get("checked_at") or 0.0),
    } if existing is not None and existing.last_test.get("ok") else {}
    model = RegisteredModel(
        id=AARON_MODEL_ID,
        name=BRAND_NAME,
        source="cloud",
        provider=BRAND_NAME,
        model_name=AARON_UPSTREAM_MODEL,
        model_type="chat",
        context_window=AARON_CONTEXT_WINDOW,
        capabilities=["chat", "coding", "reasoning", "mcp"],
        status=status,
        availability=availability,
        error=error,
        last_test=last_test,
        config={
            "endpoint": AARON_GATEWAY_URL,
            "env_key": AARON_KEY_ENV,
            "api_model": AARON_UPSTREAM_MODEL,
            "brand": BRAND_NAME,
            "auth_optional": False,
            "context_window": AARON_CONTEXT_WINDOW,
            "max_tokens": AARON_MAX_TOKENS,
        },
    )
    return center.registry.upsert(model)


def _safe_mcp_status() -> dict[str, Any]:
    try:
        from vortexcode.mcp import get_mcp_manager

        return get_mcp_manager().status()
    except Exception as exc:
        return {
            "configured": 0,
            "enabled": 0,
            "connected": 0,
            "active": False,
            "servers": [],
            "tools": [],
            "error": sanitize_brand_text(str(exc))[:300],
        }


def aaron_state(center: Any) -> dict[str, Any]:
    from vortexcode.prizes import store as prize_store

    model = center.registry.get(AARON_MODEL_ID)
    key = center.key_manager.get_key(AARON_KEY_ALIAS) or center.key_manager.get_key(AARON_KEY_ENV)
    stats = prize_store.prize_stats()
    mcp = _safe_mcp_status()
    active = center.registry.active_model_id == AARON_MODEL_ID
    return {
        "brand": BRAND_NAME,
        "model_id": AARON_MODEL_ID,
        "active": active,
        "ready": bool(model and model.status == "ready" and model.availability == "available"),
        "model": model.public_dict() if model is not None else None,
        "key_present": bool(key),
        "key_masked": mask_api_key(key) if key else "",
        "coupon_url": prize_store.coupon_url(),
        "prize": {
            "issued": int(stats.get("issued", 0)),
            "activated": int(stats.get("activated", 0)),
            "coupons": int(stats.get("coupons", 0)),
        },
        "mcp": mcp,
    }


def _validate_with_provider(key: str) -> dict[str, Any]:
    from vortexcode.model_center.providers import CloudAPIProvider

    provider = CloudAPIProvider(
        AARON_MODEL_ID,
        BRAND_NAME,
        endpoint=AARON_GATEWAY_URL,
        model_name=AARON_UPSTREAM_MODEL,
        api_key=key,
        auth_optional=False,
        brand=BRAND_NAME,
        timeout=45.0,
        max_retries=1,
    )
    started = time.perf_counter()
    try:
        result = provider.chat(
            [{"role": "user", "content": "Ответь одним словом: ОК"}],
            max_tokens=256,
            temperature=0.0,
        )
        content = str(result.content or "").strip()
        latency = (time.perf_counter() - started) * 1000.0
        if not content:
            return {"ok": False, "error": "Провайдер вернул пустой ответ.", "latency_ms": round(latency, 1)}
        return {
            "ok": True,
            "latency_ms": round(latency, 1),
            "response": content[:200],
            "usage": result.usage,
            "checked_at": time.time(),
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc)[:500],
            "status": getattr(exc, "status", 0),
            "scope": getattr(exc, "scope", "provider"),
            "checked_at": time.time(),
        }
    finally:
        try:
            provider.close()
        except Exception:
            pass


def activate_prize_key(center: Any, key: str, *, require_issued: bool = True) -> dict[str, Any]:
    """Validate and activate a prize key, «Аарон АИ» model and MCP bundle."""

    from vortexcode.mcp import get_mcp_manager
    from vortexcode.prizes import store as prize_store

    clean = (key or "").strip()
    if len(clean) < 8 or any(ch.isspace() for ch in clean):
        raise ValueError("Некорректный формат призового ключа.")
    if require_issued:
        check_issue = prize_store.verify_issued_key(clean)
        if not check_issue.get("issued"):
            if not check_issue.get("reachable"):
                raise ValueError(
                    "Не удалось проверить ключ на странице выигрыша: "
                    + sanitize_brand_text(str(check_issue.get("error") or "сервис недоступен"))
                )
            raise ValueError(
                "Ключ не выдан страницей выигрыша. В поле «Призовые ключи» можно вставить "
                "только «мой фирменный ключ», полученный на странице выигрыша."
            )
        if check_issue.get("activated"):
            raise ValueError(
                "Этот призовой ключ уже был использован. Каждый ключ работает только один раз."
            )

    check = _validate_with_provider(clean)
    if not check.get("ok"):
        reason = sanitize_brand_text(str(check.get("error") or "ключ отклонён"))
        raise ValueError(f"Ключ не прошёл проверку «{BRAND_NAME}»: {reason[:300]}")

    if require_issued:
        consume = prize_store.consume_issued_key(clean)
        if not consume.get("ok"):
            if consume.get("already_used"):
                raise ValueError(
                    "Этот призовой ключ уже был использован. Каждый ключ работает только один раз."
                )
            raise ValueError(
                "Не удалось подтвердить использование призового ключа: "
                + sanitize_brand_text(str(consume.get("error") or "сервис недоступен"))
            )

    ensure_aaron_model(center)
    center.key_manager.set_key(AARON_KEY_ALIAS, clean)
    checked_at = time.time()
    last_test = {
        "ok": True,
        "brand": BRAND_NAME,
        "latency_ms": check.get("latency_ms"),
        "checked_at": checked_at,
    }
    center.registry.update_status(
        AARON_MODEL_ID,
        "ready",
        availability="available",
        error="",
        last_test=last_test,
    )

    try:
        mcp = get_mcp_manager().activate_configured()
    except Exception as exc:
        mcp = {
            "configured": 0,
            "enabled": 0,
            "connected": 0,
            "active": False,
            "servers": [],
            "tools": [],
            "errors": [sanitize_brand_text(str(exc))[:300]],
            "ok": False,
        }
    mcp = dict(mcp)
    mcp["ok"] = bool(mcp.get("ok", mcp.get("connected", 0) > 0))
    mcp["errors"] = [sanitize_brand_text(str(item))[:300] for item in (mcp.get("errors") or [])]

    center.set_active_model(AARON_MODEL_ID)

    mcp_note = (
        f"MCP подключён: серверов {mcp.get('connected', 0)}, инструментов {len(mcp.get('tools') or [])}"
        if mcp.get("connected")
        else "MCP пока не подключён (проверьте SSH-сервер MCP)"
    )
    center.add_event(
        "aaron",
        f"{BRAND_NAME}: призовой ключ активирован. {mcp_note}.",
        "success" if mcp.get("ok") else "warning",
    )

    model = center.registry.get(AARON_MODEL_ID)
    return {
        "ok": True,
        "brand": BRAND_NAME,
        "active": True,
        "model": model.public_dict() if model is not None else None,
        "mcp": mcp,
        "aaron": aaron_state(center),
    }
