"""Compatibility scoring and one-click recommendations for local models.

The estimator accounts for weights, KV cache, runtime overhead, partial GPU
offload and CPU fallback. It deliberately refuses to claim a model is usable
only because its file fits on disk: a model is recommended only when the
estimated resident memory fits the machine with a safety margin.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .catalog import LOCAL_MODEL_CATALOG, LocalModelSpec, ModelVariant
from .hardware import GIB, HardwareProfile

SAFETY_RAM = 0.88
SAFETY_VRAM = 0.92


@dataclass
class Compatibility:
    model_id: str
    quant: str
    size_gb: float
    context: int
    kv_cache_gb: float
    weights_gb: float
    overhead_gb: float
    total_gb: float
    vram_used_gb: float
    ram_used_gb: float
    gpu_layers: int
    total_layers: int
    gpu_fraction: float
    status: str
    level: str
    speed: str
    reason: str

    @property
    def usable(self) -> bool:
        return self.status in {"excellent", "good", "tight", "cpu"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "quant": self.quant,
            "size_gb": self.size_gb,
            "context": self.context,
            "kv_cache_gb": self.kv_cache_gb,
            "weights_gb": self.weights_gb,
            "overhead_gb": self.overhead_gb,
            "total_gb": self.total_gb,
            "vram_used_gb": self.vram_used_gb,
            "ram_used_gb": self.ram_used_gb,
            "gpu_layers": self.gpu_layers,
            "total_layers": self.total_layers,
            "gpu_fraction": round(self.gpu_fraction, 3),
            "status": self.status,
            "level": self.level,
            "speed": self.speed,
            "reason": self.reason,
            "usable": self.usable,
        }


def _round(value: float) -> float:
    return round(float(value), 2)


def _speed_label(tokens_per_second: float) -> str:
    if tokens_per_second >= 45:
        return "very fast"
    if tokens_per_second >= 20:
        return "fast"
    if tokens_per_second >= 8:
        return "usable"
    if tokens_per_second > 0:
        return "slow"
    return "very slow"


def estimate_context(spec: LocalModelSpec, profile: HardwareProfile, requested: int) -> int:
    """Clamp a requested context window to something the machine can hold."""

    desired = max(2048, min(int(requested or spec.context_window), spec.context_window))
    weights = spec.default_variant().size_gb
    available = max(profile.ram_total_gb, profile.ram_available_gb, 4.0)
    if profile.gpu_total_vram_gb > 0:
        available = max(available, profile.gpu_total_vram_gb)
    while desired > 2048:
        kv = spec.kv_cache_gb(desired)
        if weights + kv + 1.2 <= available * SAFETY_RAM:
            break
        desired = int(desired * 0.75 // 512) * 512
    return max(2048, desired)


def estimate_compatibility(
    spec: LocalModelSpec,
    variant: ModelVariant,
    profile: HardwareProfile,
    context: int | None = None,
    backend: str = "llama.cpp",
) -> Compatibility:
    ctx = int(context or min(spec.context_window, 8192))
    ctx = max(2048, min(ctx, spec.context_window))
    weights = variant.size_bytes / GIB
    kv = spec.kv_cache_gb(ctx)
    overhead = weights * 0.10 + 0.45
    total = weights + kv + overhead
    vram_limit = profile.gpu_total_vram_gb * SAFETY_VRAM if profile.gpu_total_vram_gb > 0 else 0.0

    gpu_layers = 0
    gpu_fraction = 0.0
    vram_used = 0.0
    ram_used = total
    if vram_limit > 0:
        if total <= vram_limit:
            gpu_fraction = 1.0
            gpu_layers = spec.layers
            vram_used = total
            ram_used = overhead
        else:
            usable_vram = max(0.0, vram_limit - overhead - kv)
            gpu_fraction = max(0.0, min(1.0, usable_vram / weights))
            gpu_layers = int(spec.layers * gpu_fraction)
            vram_used = min(vram_limit, overhead + kv + weights * gpu_fraction)
            ram_used = weights * (1.0 - gpu_fraction) + kv + overhead
    else:
        ram_used = total

    ram_budget = max(1.0, profile.ram_total_gb * SAFETY_RAM)
    available_ram = profile.ram_available_gb if profile.ram_available_gb > 0 else profile.ram_total_gb
    free_budget = max(1.0, available_ram * SAFETY_RAM)
    status = "cpu"
    level = "warning"
    reason = "Инференс на CPU (GPU не обнаружен)."

    if profile.ram_total_gb <= 0:
        status = "unknown"
        level = "warning"
        reason = "Не удалось определить объём оперативной памяти."
    elif gpu_fraction >= 0.995 and vram_used <= vram_limit:
        if total <= vram_limit * 0.98:
            status = "excellent"
            level = "ok"
            reason = f"Полностью помещается в VRAM ({total:.1f} ГБ)."
        else:
            status = "good"
            level = "ok"
            reason = "Полная выгрузка на GPU с небольшим запасом."
    elif gpu_fraction >= 0.5:
        status = "good"
        level = "ok"
        reason = f"Частичная выгрузка: {gpu_layers}/{spec.layers} слоёв на GPU."
    elif gpu_fraction > 0:
        status = "tight"
        level = "warning"
        reason = f"Только {gpu_layers}/{spec.layers} слоёв на GPU, основная работа на CPU."
    elif profile.gpu_total_vram_gb > 0:
        status = "cpu"
        level = "warning"
        reason = "VRAM недостаточно для выгрузки слоёв; инференс на CPU."

    if status in {"excellent", "good", "tight", "cpu"}:
        if gpu_fraction >= 0.995:
            tps = spec.speed * 1.25
        elif gpu_fraction >= 0.5:
            tps = spec.speed * (0.6 + 0.5 * gpu_fraction)
        elif gpu_fraction > 0:
            tps = spec.speed * 0.35
        else:
            tps = spec.speed * 0.22
        tps *= max(0.35, min(1.4, profile.cpu_threads / 8))
        speed = _speed_label(tps)
        if ram_used > free_budget:
            if ram_used <= ram_budget:
                if status in {"excellent", "good"}:
                    status = "tight"
                level = "warning"
                reason = (
                    f"Нужно ~{ram_used:.1f} ГБ RAM, свободно сейчас {available_ram:.1f} ГБ "
                    f"из {profile.ram_total_gb:.1f} ГБ — закройте лишние приложения."
                )
            else:
                status = "insufficient"
                level = "danger"
                speed = "n/a"
                reason = (
                    f"Недостаточно RAM: нужно ~{ram_used:.1f} ГБ, доступно "
                    f"{profile.ram_total_gb:.1f} ГБ (запас {int(SAFETY_RAM * 100)}%)."
                )
    elif status == "unknown":
        speed = "unknown"
    else:  # pragma: no cover - defensive
        status = "insufficient"
        level = "danger"
        speed = "n/a"
        reason = "Модель не помещается в доступную память."

    if profile.disk_free_gb and profile.disk_free_gb < variant.size_gb * 1.05:
        status = "insufficient"
        level = "danger"
        speed = "n/a"
        reason = (
            f"Недостаточно места на диске: файл {variant.size_gb:.1f} ГБ, "
            f"свободно {profile.disk_free_gb:.1f} ГБ."
        )

    return Compatibility(
        model_id=spec.id,
        quant=variant.quant,
        size_gb=_round(weights),
        context=ctx,
        kv_cache_gb=_round(kv),
        weights_gb=_round(weights),
        overhead_gb=_round(overhead),
        total_gb=_round(total),
        vram_used_gb=_round(vram_used),
        ram_used_gb=_round(ram_used),
        gpu_layers=gpu_layers,
        total_layers=spec.layers,
        gpu_fraction=gpu_fraction,
        status=status,
        level=level,
        speed=speed,
        reason=reason,
    )


def choose_quant(
    spec: LocalModelSpec,
    profile: HardwareProfile,
    preferred: str = "Q4_K_M",
    context: int | None = None,
) -> tuple[ModelVariant, Compatibility]:
    """Pick the best quantization that actually fits the detected hardware."""

    order = [preferred, "Q4_K_M", "IQ4_XS", "Q5_K_M", "Q6_K", "Q8_0"]
    seen: set[str] = set()
    candidates: list[ModelVariant] = []
    for quant in order:
        if not quant or quant.lower() in seen:
            continue
        seen.add(quant.lower())
        variant = spec.variant(quant)
        if variant is not None:
            candidates.append(variant)
    for variant in spec.variants:
        if variant.quant.lower() not in seen:
            candidates.append(variant)
            seen.add(variant.quant.lower())
    best: tuple[ModelVariant, Compatibility] | None = None
    fallback: tuple[ModelVariant, Compatibility] | None = None
    for variant in candidates:
        compat = estimate_compatibility(spec, variant, profile, context=context)
        if compat.usable:
            rank = (compat.status == "excellent", compat.status == "good", variant.quality)
            current = (best[1].status == "excellent", best[1].status == "good", best[0].quality) if best else None
            if best is None or rank > current:  # type: ignore[operator]
                best = (variant, compat)
        if fallback is None or compat.ram_used_gb < fallback[1].ram_used_gb:
            fallback = (variant, compat)
    if best is not None:
        return best
    assert fallback is not None
    return fallback


def _rank(profile: HardwareProfile, contexts: dict[str, int]) -> list[tuple[LocalModelSpec, ModelVariant, Compatibility]]:
    rows = []
    for spec in LOCAL_MODEL_CATALOG:
        variant, compat = choose_quant(spec, profile, "Q4_K_M", context=contexts.get(spec.id))
        rows.append((spec, variant, compat))
    return rows


def recommend_models(profile: HardwareProfile, requested_context: int | None = None) -> dict[str, Any]:
    """Return six concrete recommendations with model, quant and reason."""

    contexts = {
        spec.id: requested_context or min(spec.context_window, 8192)
        for spec in LOCAL_MODEL_CATALOG
    }
    rows = _rank(profile, contexts)
    usable = [(s, v, c) for s, v, c in rows if c.usable]
    result: dict[str, Any] = {
        "categories": {},
        "hardware_summary": profile.topology_label(),
        "total_models": len(rows),
        "usable_models": len(usable),
        "verified_at": _catalog_date(),
    }

    def pick(key: str, title: str, predicate) -> None:
        pool = [(s, v, c) for s, v, c in (usable or rows) if predicate(s, v, c)]
        pool = pool or usable or rows
        if not pool:
            return
        spec, variant, compat = pool[0]
        result["categories"][key] = {
            "title": title,
            "model_id": spec.id,
            "model_name": spec.name,
            "quant": variant.quant,
            "size_gb": variant.size_gb,
            "reason": compat.reason,
            "compatibility": compat.to_dict(),
        }

    coding_sorted = sorted(
        (r for r in usable if "coder" in r[0].tags) or usable,
        key=lambda r: (r[0].coding, r[0].quality, -r[1].size_gb),
        reverse=True,
    )
    if coding_sorted:
        s, v, c = coding_sorted[0]
        result["categories"]["best_coding"] = {
            "title": "Лучшая для программирования",
            "model_id": s.id,
            "model_name": s.name,
            "quant": v.quant,
            "size_gb": v.size_gb,
            "reason": c.reason,
            "compatibility": c.to_dict(),
        }

    speed_sorted = sorted(usable or rows, key=lambda r: (r[2].speed != "n/a", r[0].speed, -r[1].size_gb), reverse=True)
    if speed_sorted:
        s, v, c = speed_sorted[0]
        result["categories"]["fastest"] = {
            "title": "Самая быстрая",
            "model_id": s.id,
            "model_name": s.name,
            "quant": v.quant,
            "size_gb": v.size_gb,
            "reason": f"{c.speed}; " + c.reason,
            "compatibility": c.to_dict(),
        }

    compact_sorted = sorted(usable or rows, key=lambda r: r[1].size_gb)
    if compact_sorted:
        s, v, c = compact_sorted[0]
        result["categories"]["most_compact"] = {
            "title": "Самая компактная",
            "model_id": s.id,
            "model_name": s.name,
            "quant": v.quant,
            "size_gb": v.size_gb,
            "reason": c.reason,
            "compatibility": c.to_dict(),
        }

    quality_sorted = sorted(usable or rows, key=lambda r: (r[0].quality, r[0].reasoning), reverse=True)
    if quality_sorted:
        s, v, c = quality_sorted[0]
        result["categories"]["best_quality"] = {
            "title": "Лучшее качество при имеющемся оборудовании",
            "model_id": s.id,
            "model_name": s.name,
            "quant": v.quant,
            "size_gb": v.size_gb,
            "reason": c.reason,
            "compatibility": c.to_dict(),
        }

    long_context = [
        r for r in (usable or rows)
        if "long-context" in r[0].tags or r[0].context_window >= 65536
    ]
    long_sorted = sorted(
        long_context or (usable or rows),
        key=lambda r: (r[0].context_window, r[0].quality),
        reverse=True,
    )
    if long_sorted:
        s, v, c = long_sorted[0]
        result["categories"]["long_context"] = {
            "title": "Лучшая для длинного контекста",
            "model_id": s.id,
            "model_name": s.name,
            "quant": v.quant,
            "context": min(s.context_window, max(8192, c.context)),
            "size_gb": v.size_gb,
            "reason": c.reason,
            "compatibility": c.to_dict(),
        }

    universal_sorted = sorted(
        (r for r in usable if "universal" in r[0].tags or "coder" in r[0].tags) or (usable or rows),
        key=lambda r: (r[0].quality * 0.5 + r[0].coding * 0.3 + r[0].reasoning * 0.2),
        reverse=True,
    )
    if universal_sorted:
        s, v, c = universal_sorted[0]
        result["categories"]["universal"] = {
            "title": "Лучшая универсальная",
            "model_id": s.id,
            "model_name": s.name,
            "quant": v.quant,
            "size_gb": v.size_gb,
            "reason": c.reason,
            "compatibility": c.to_dict(),
        }

    result["matrix"] = [
        {
            "model_id": s.id,
            "model_name": s.name,
            "quant": v.quant,
            "size_gb": v.size_gb,
            **{
                k: c.to_dict()[k]
                for k in ("status", "level", "speed", "ram_used_gb", "vram_used_gb", "gpu_layers", "total_layers", "reason", "usable")
            },
        }
        for s, v, c in rows
    ]
    return result


def _catalog_date() -> str:
    from .catalog import CATALOG_VERIFIED_AT

    return CATALOG_VERIFIED_AT
