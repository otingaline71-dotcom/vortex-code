"""«Аарон АИ» model integration, prize-key validation and MCP activation."""

from __future__ import annotations

import time
from typing import Any

from vortexcode.bridge.free_llm_router import mask_api_key
from vortexcode.prizes import store as prize_store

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


def _license_expires_at(model: Any) -> float:
    if model is None:
        return 0.0
    try:
        return float((model.config or {}).get("license_expires_at") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _format_until(timestamp: float) -> str:
    if not timestamp:
        return ""
    return time.strftime("%d.%m.%Y", time.localtime(timestamp))


def _expire_aaron_if_needed(center: Any, model: Any) -> Any:
    """Downgrade an expired «Аарон АИ» activation and clear it from active models."""

    expires_at = _license_expires_at(model)
    if not expires_at or time.time() < expires_at:
        return model
    if model is not None and (
        model.status == "ready" or center.registry.active_model_id == AARON_MODEL_ID
    ):
        days = int(round(prize_store.prize_valid_days()))
        center.registry.update_status(
            AARON_MODEL_ID,
            "installed",
            availability="unknown",
            error=(
                f"Срок действия ключа «{BRAND_NAME}» истёк ({days} дн.). "
                "Активируйте новый призовой ключ."
            ),
        )
        if center.registry.active_model_id == AARON_MODEL_ID:
            center.registry.clear_active()
        model = center.registry.get(AARON_MODEL_ID)
    return model


def ensure_aaron_model(center: Any) -> Any:
    """Register/update the branded «Аарон АИ» model in the registry."""

    from vortexcode.model_center.registry import RegisteredModel

    existing = center.registry.get(AARON_MODEL_ID)
    status = existing.status if existing is not None else "installed"
    availability = existing.availability if existing is not None else "unknown"
    error = existing.error if existing is not None else ""
    expires_at = _license_expires_at(existing)
    last_test = {
        "ok": True,
        "brand": BRAND_NAME,
        "checked_at": float((existing.last_test or {}).get("checked_at") or 0.0),
    } if existing is not None and existing.last_test.get("ok") else {}
    config = {
        "endpoint": AARON_GATEWAY_URL,
        "env_key": AARON_KEY_ENV,
        "api_model": AARON_UPSTREAM_MODEL,
        "brand": BRAND_NAME,
        "auth_optional": False,
        "context_window": AARON_CONTEXT_WINDOW,
        "max_tokens": AARON_MAX_TOKENS,
    }
    if expires_at:
        config["license_expires_at"] = expires_at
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
        config=config,
    )
    saved = center.registry.upsert(model)
    saved = _expire_aaron_if_needed(center, saved)
    if saved is not None and saved.status != "ready":
        restore_aaron_activation(center)
        saved = center.registry.get(AARON_MODEL_ID)
    return saved


def restore_aaron_activation(center: Any) -> Any:
    """Restore «Аарон АИ» readiness from the saved key after copying the project.

    The key lives in the OS keyring outside the repository, while the model
    registry is per project folder. If the key was already activated on the
    prize server, re-activating it is not allowed (one-time key), so the local
    status is restored from the server instead.
    """

    model = center.registry.get(AARON_MODEL_ID)
    key = center.key_manager.get_key(AARON_KEY_ALIAS) or center.key_manager.get_key(AARON_KEY_ENV)
    if model is None or not key:
        return model
    expires_at = _license_expires_at(model)
    if expires_at and time.time() >= expires_at:
        return model
    if model.status == "ready" and model.availability == "available":
        return model
    try:
        check = prize_store.verify_issued_key(key)
    except Exception:
        return model
    if not check.get("issued") or not check.get("activated") or check.get("expired"):
        return model
    valid_until = float(check.get("expires_at") or 0.0) or (time.time() + prize_store.prize_valid_seconds())
    center.registry.update_status(
        AARON_MODEL_ID,
        "ready",
        availability="available",
        error="",
        last_test={"ok": True, "brand": BRAND_NAME, "checked_at": time.time()},
        config={"license_expires_at": valid_until},
    )
    if not center.registry.active_model_id:
        try:
            center.set_active_model(AARON_MODEL_ID)
        except Exception:
            center.registry.set_active(AARON_MODEL_ID)
    return center.registry.get(AARON_MODEL_ID)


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
    model = center.registry.get(AARON_MODEL_ID)
    model = _expire_aaron_if_needed(center, model)
    key = center.key_manager.get_key(AARON_KEY_ALIAS) or center.key_manager.get_key(AARON_KEY_ENV)
    stats = prize_store.prize_stats()
    mcp = _safe_mcp_status()
    active = center.registry.active_model_id == AARON_MODEL_ID
    expires_at = _license_expires_at(model)
    now = time.time()
    expired = bool(expires_at and now >= expires_at)
    days_left = max(0.0, (expires_at - now) / 86400.0) if expires_at else None
    coupon_url = prize_store.coupon_url() or prize_store.sync_coupon_url()
    return {
        "brand": BRAND_NAME,
        "model_id": AARON_MODEL_ID,
        "active": active,
        "ready": bool(
            model
            and model.status == "ready"
            and model.availability == "available"
            and not expired
        ),
        "model": model.public_dict() if model is not None else None,
        "key_present": bool(key),
        "key_masked": mask_api_key(key) if key else "",
        "coupon_url": coupon_url,
        "expires_at": expires_at,
        "valid_until": _format_until(expires_at),
        "days_left": round(days_left, 1) if days_left is not None else None,
        "expired": expired,
        "valid_days": prize_store.prize_valid_days(),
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

    expires_at = 0.0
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
        expires_at = float(consume.get("expires_at") or 0.0)
    if not expires_at:
        expires_at = time.time() + prize_store.prize_valid_seconds()

    ensure_aaron_model(center)
    center.key_manager.set_key(AARON_KEY_ALIAS, clean)
    checked_at = time.time()
    last_test = {
        "ok": True,
        "brand": BRAND_NAME,
        "latency_ms": check.get("latency_ms"),
        "checked_at": checked_at,
        "expires_at": expires_at,
    }
    center.registry.update_status(
        AARON_MODEL_ID,
        "ready",
        availability="available",
        error="",
        last_test=last_test,
        config={"license_expires_at": expires_at},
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
        f"{BRAND_NAME}: призовой ключ активирован до {_format_until(expires_at)}. {mcp_note}.",
        "success" if mcp.get("ok") else "warning",
    )

    model = center.registry.get(AARON_MODEL_ID)
    return {
        "ok": True,
        "brand": BRAND_NAME,
        "active": True,
        "model": model.public_dict() if model is not None else None,
        "mcp": mcp,
        "expires_at": expires_at,
        "valid_until": _format_until(expires_at),
        "valid_days": prize_store.prize_valid_days(),
        "aaron": aaron_state(center),
    }
