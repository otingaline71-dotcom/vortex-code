"""Local GGUF model catalog with verified Hugging Face download URLs.

Every URL in this catalog was checked against Hugging Face (HTTP 200) and the
listed size is the real ``Content-Length`` of the file. Sizes for additional
quantizations are obtained at install time from the download manager when the
provider reports ``Content-Length``; the values below are used for planning
before the download starts.

Scores are editorial estimates used only for ranking recommendations, never
presented as benchmark numbers.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

HF = "https://huggingface.co"
CATALOG_VERIFIED_AT = "2026-12-08"


@dataclass(frozen=True)
class ModelVariant:
    quant: str
    filename: str
    url: str
    size_bytes: int
    quality: int
    note: str = ""

    @property
    def size_gb(self) -> float:
        return round(self.size_bytes / 1024**3, 2)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["size_gb"] = self.size_gb
        return data


@dataclass(frozen=True)
class LocalModelSpec:
    id: str
    name: str
    family: str
    params_b: float
    description: str
    purpose: str
    license: str
    license_url: str
    repo: str
    context_window: int
    layers: int
    kv_heads: int
    head_dim: int
    tags: tuple[str, ...]
    variants: tuple[ModelVariant, ...]
    coding: int
    reasoning: int
    speed: int
    quality: int
    homepage: str = ""
    verified_at: str = CATALOG_VERIFIED_AT

    @property
    def source_url(self) -> str:
        return self.homepage or f"{HF}/{self.repo}"

    def kv_cache_gb(self, context: int, bytes_per_element: int = 2) -> float:
        """Approximate KV cache for a context window (GQA/MHA formula)."""

        per_token = 2 * self.layers * self.kv_heads * self.head_dim * bytes_per_element
        return round(per_token * max(0, context) / 1024**3, 3)

    def default_variant(self) -> ModelVariant:
        preferred = ("Q4_K_M", "Q5_K_M", "IQ4_XS", "Q6_K", "Q8_0")
        by_quant = {v.quant: v for v in self.variants}
        for quant in preferred:
            if quant in by_quant:
                return by_quant[quant]
        return self.variants[0]

    def variant(self, quant: str) -> ModelVariant | None:
        for item in self.variants:
            if item.quant.lower() == (quant or "").lower():
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "family": self.family,
            "params_b": self.params_b,
            "description": self.description,
            "purpose": self.purpose,
            "license": self.license,
            "license_url": self.license_url,
            "repo": self.repo,
            "source_url": self.source_url,
            "context_window": self.context_window,
            "layers": self.layers,
            "kv_heads": self.kv_heads,
            "head_dim": self.head_dim,
            "tags": list(self.tags),
            "coding": self.coding,
            "reasoning": self.reasoning,
            "speed": self.speed,
            "quality": self.quality,
            "verified_at": self.verified_at,
            "variants": [v.to_dict() for v in self.variants],
        }


def _qwen(
    model_id: str,
    name: str,
    params_b: float,
    description: str,
    purpose: str,
    context: int,
    layers: int,
    kv_heads: int,
    tags: tuple[str, ...],
    coding: int,
    reasoning: int,
    speed: int,
    quality: int,
    variants: tuple[tuple[str, str, int], ...],
) -> LocalModelSpec:
    repo_id = f"bartowski/{name}-GGUF"
    return LocalModelSpec(
        id=model_id,
        name=name,
        family="Qwen2.5-Coder",
        params_b=params_b,
        description=description,
        purpose=purpose,
        license="Apache-2.0",
        license_url="https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct/blob/main/LICENSE",
        repo=repo_id,
        context_window=context,
        layers=layers,
        kv_heads=kv_heads,
        head_dim=128,
        tags=tags,
        variants=tuple(
            ModelVariant(
                quant=quant,
                filename=f"{name}-{quant}.gguf",
                url=f"{HF}/{repo_id}/resolve/main/{name}-{quant}.gguf?download=true",
                size_bytes=size,
                quality=quality_score,
            )
            for quant, _suffix, size in variants
            for quality_score in [_quant_quality(quant)]
        ),
        coding=coding,
        reasoning=reasoning,
        speed=speed,
        quality=quality,
    )


def _quant_quality(quant: str) -> int:
    table = {
        "Q8_0": 98,
        "Q6_K": 95,
        "Q5_K_M": 92,
        "Q4_K_M": 86,
        "IQ4_XS": 82,
        "Q3_K_M": 72,
        "Q2_K": 55,
    }
    return table.get(quant, 80)


LOCAL_MODEL_CATALOG: tuple[LocalModelSpec, ...] = (
    _qwen(
        "qwen2.5-coder-1.5b",
        "Qwen2.5-Coder-1.5B-Instruct",
        1.5,
        "Самый компактный кодер Qwen2.5: быстрый старт на слабом ноутбуке и CPU.",
        "Автодополнение, небольшие скрипты, быстрые правки.",
        32768,
        28,
        2,
        ("coder", "tiny", "fast"),
        62,
        48,
        98,
        62,
        (("Q4_K_M", "", 986048800), ("Q5_K_M", "", 1125050656)),
    ),
    _qwen(
        "qwen2.5-coder-3b",
        "Qwen2.5-Coder-3B-Instruct",
        3.0,
        "Компактная модель для повседневного кодинга на 8–16 ГБ RAM.",
        "Повседневные задачи, тесты, рефакторинг небольших файлов.",
        32768,
        36,
        2,
        ("coder", "small", "balanced"),
        72,
        58,
        90,
        72,
        (("Q4_K_M", "", 1929903360),),
    ),
    _qwen(
        "qwen2.5-coder-7b",
        "Qwen2.5-Coder-7B-Instruct",
        7.6,
        "Лучший баланс качества и скорости среди локальных кодеров среднего класса.",
        "Основная локальная модель для программирования.",
        32768,
        28,
        4,
        ("coder", "medium", "recommended", "long-context"),
        86,
        72,
        75,
        86,
        (
            ("IQ4_XS", "", 4218473248),
            ("Q4_K_M", "", 4683074336),
            ("Q5_K_M", "", 5444832032),
            ("Q8_0", "", 8098525984),
        ),
    ),
    _qwen(
        "qwen2.5-coder-14b",
        "Qwen2.5-Coder-14B-Instruct",
        14.8,
        "Продвинутый кодер для сложных задач при наличии 24+ ГБ памяти.",
        "Сложный рефакторинг, архитектура, многофайловые изменения.",
        32768,
        48,
        8,
        ("coder", "large", "reasoning"),
        90,
        78,
        55,
        90,
        (("Q4_K_M", "", 8988111072), ("Q5_K_M", "", 10508873952)),
    ),
    _qwen(
        "qwen2.5-coder-32b",
        "Qwen2.5-Coder-32B-Instruct",
        32.8,
        "Топовая локальная модель каталога для серьёзной разработки.",
        "Сложные проекты, глубокий анализ, генерация больших модулей.",
        32768,
        64,
        8,
        ("coder", "flagship", "gpu-24gb"),
        95,
        84,
        35,
        95,
        (("Q4_K_M", "", 19851336672),),
    ),
    LocalModelSpec(
        id="deepseek-coder-v2-lite",
        name="DeepSeek-Coder-V2-Lite-Instruct",
        family="DeepSeek-Coder-V2",
        params_b=16.0,
        description="MoE-модель (16B всего, ~2.4B активных) с сильным кодингом и математикой.",
        purpose="Кодинг, рассуждения, задачи с длинным контекстом.",
        license="DeepSeek License",
        license_url="https://huggingface.co/deepseek-ai/DeepSeek-Coder-V2-Lite-Instruct/blob/main/LICENSE",
        repo="bartowski/DeepSeek-Coder-V2-Lite-Instruct-GGUF",
        context_window=131072,
        layers=27,
        kv_heads=16,
        head_dim=128,
        tags=("coder", "moe", "reasoning", "long-context"),
        variants=(
            ModelVariant(
                "Q4_K_M",
                "DeepSeek-Coder-V2-Lite-Instruct-Q4_K_M.gguf",
                f"{HF}/bartowski/DeepSeek-Coder-V2-Lite-Instruct-GGUF/resolve/main/DeepSeek-Coder-V2-Lite-Instruct-Q4_K_M.gguf?download=true",
                10364416768,
                86,
            ),
            ModelVariant(
                "Q6_K",
                "DeepSeek-Coder-V2-Lite-Instruct-Q6_K.gguf",
                f"{HF}/bartowski/DeepSeek-Coder-V2-Lite-Instruct-GGUF/resolve/main/DeepSeek-Coder-V2-Lite-Instruct-Q6_K.gguf?download=true",
                14066972416,
                95,
            ),
        ),
        coding=88,
        reasoning=86,
        speed=68,
        quality=88,
    ),
    LocalModelSpec(
        id="llama-3.2-3b",
        name="Llama-3.2-3B-Instruct",
        family="Llama 3.2",
        params_b=3.2,
        description="Универсальная компактная модель Meta для чата и простых задач.",
        purpose="Диалоги, объяснения, лёгкий кодинг на слабом железе.",
        license="Llama 3.2 Community License",
        license_url="https://huggingface.co/meta-llama/Llama-3.2-3B-Instruct/blob/main/LICENSE",
        repo="bartowski/Llama-3.2-3B-Instruct-GGUF",
        context_window=131072,
        layers=28,
        kv_heads=8,
        head_dim=128,
        tags=("chat", "small", "long-context", "universal"),
        variants=(
            ModelVariant(
                "Q4_K_M",
                "Llama-3.2-3B-Instruct-Q4_K_M.gguf",
                f"{HF}/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q4_K_M.gguf?download=true",
                2019377696,
                86,
            ),
            ModelVariant(
                "Q5_K_M",
                "Llama-3.2-3B-Instruct-Q5_K_M.gguf",
                f"{HF}/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q5_K_M.gguf?download=true",
                2322154016,
                92,
            ),
            ModelVariant(
                "Q8_0",
                "Llama-3.2-3B-Instruct-Q8_0.gguf",
                f"{HF}/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q8_0.gguf?download=true",
                3421899296,
                98,
            ),
        ),
        coding=58,
        reasoning=62,
        speed=92,
        quality=66,
    ),
    LocalModelSpec(
        id="llama-3.3-70b",
        name="Llama-3.3-70B-Instruct",
        family="Llama 3.3",
        params_b=70.6,
        description="Крупная модель Meta для сложных рассуждений; требует много RAM/VRAM.",
        purpose="Тяжёлые задачи, длинный контекст, качественные объяснения.",
        license="Llama 3.3 Community License",
        license_url="https://huggingface.co/meta-llama/Llama-3.3-70B-Instruct/blob/main/LICENSE",
        repo="bartowski/Llama-3.3-70B-Instruct-GGUF",
        context_window=131072,
        layers=80,
        kv_heads=8,
        head_dim=128,
        tags=("chat", "reasoning", "large", "long-context"),
        variants=(
            ModelVariant(
                "Q4_K_M",
                "Llama-3.3-70B-Instruct-Q4_K_M.gguf",
                f"{HF}/bartowski/Llama-3.3-70B-Instruct-GGUF/resolve/main/Llama-3.3-70B-Instruct-Q4_K_M.gguf?download=true",
                42520398816,
                86,
            ),
        ),
        coding=82,
        reasoning=88,
        speed=18,
        quality=91,
    ),
    LocalModelSpec(
        id="mistral-7b-v0.3",
        name="Mistral-7B-Instruct-v0.3",
        family="Mistral",
        params_b=7.2,
        description="Проверенная универсальная модель Mistral с Apache-2.0 лицензией.",
        purpose="Чаты, инструкции, лёгкий кодинг, коммерческое использование.",
        license="Apache-2.0",
        license_url="https://huggingface.co/mistralai/Mistral-7B-Instruct-v0.3/blob/main/LICENSE",
        repo="bartowski/Mistral-7B-Instruct-v0.3-GGUF",
        context_window=32768,
        layers=32,
        kv_heads=8,
        head_dim=128,
        tags=("chat", "universal", "permissive"),
        variants=(
            ModelVariant(
                "Q4_K_M",
                "Mistral-7B-Instruct-v0.3-Q4_K_M.gguf",
                f"{HF}/bartowski/Mistral-7B-Instruct-v0.3-GGUF/resolve/main/Mistral-7B-Instruct-v0.3-Q4_K_M.gguf?download=true",
                4372812000,
                86,
            ),
            ModelVariant(
                "Q5_K_M",
                "Mistral-7B-Instruct-v0.3-Q5_K_M.gguf",
                f"{HF}/bartowski/Mistral-7B-Instruct-v0.3-GGUF/resolve/main/Mistral-7B-Instruct-v0.3-Q5_K_M.gguf?download=true",
                5136175328,
                92,
            ),
        ),
        coding=66,
        reasoning=65,
        speed=76,
        quality=74,
    ),
    LocalModelSpec(
        id="gemma-2-9b-it",
        name="gemma-2-9b-it",
        family="Gemma 2",
        params_b=9.2,
        description="Модель Google Gemma 2 с хорошим качеством ответов на 9B классе.",
        purpose="Универсальные ответы, объяснения, работа с текстом.",
        license="Gemma Terms of Use",
        license_url="https://ai.google.dev/gemma/terms",
        repo="bartowski/gemma-2-9b-it-GGUF",
        context_window=8192,
        layers=42,
        kv_heads=8,
        head_dim=256,
        tags=("chat", "quality", "universal"),
        variants=(
            ModelVariant(
                "Q4_K_M",
                "gemma-2-9b-it-Q4_K_M.gguf",
                f"{HF}/bartowski/gemma-2-9b-it-GGUF/resolve/main/gemma-2-9b-it-Q4_K_M.gguf?download=true",
                5761057728,
                86,
            ),
        ),
        coding=64,
        reasoning=71,
        speed=66,
        quality=80,
    ),
    LocalModelSpec(
        id="phi-4-mini-instruct",
        name="Phi-4-mini-instruct",
        family="Phi-4",
        params_b=3.8,
        description="Компактная reasoning-модель Microsoft с MIT-лицензией.",
        purpose="Логика, математика, короткие объяснения на слабом железе.",
        license="MIT",
        license_url="https://huggingface.co/microsoft/Phi-4-mini-instruct/blob/main/LICENSE",
        repo="unsloth/Phi-4-mini-instruct-GGUF",
        context_window=131072,
        layers=32,
        kv_heads=8,
        head_dim=128,
        tags=("reasoning", "small", "long-context", "permissive"),
        variants=(
            ModelVariant(
                "Q4_K_M",
                "Phi-4-mini-instruct-Q4_K_M.gguf",
                f"{HF}/unsloth/Phi-4-mini-instruct-GGUF/resolve/main/Phi-4-mini-instruct-Q4_K_M.gguf?download=true",
                2491874272,
                86,
            ),
            ModelVariant(
                "Q5_K_M",
                "Phi-4-mini-instruct-Q5_K_M.gguf",
                f"{HF}/unsloth/Phi-4-mini-instruct-GGUF/resolve/main/Phi-4-mini-instruct-Q5_K_M.gguf?download=true",
                2848127968,
                92,
            ),
        ),
        coding=61,
        reasoning=78,
        speed=88,
        quality=75,
    ),
    LocalModelSpec(
        id="codellama-7b-instruct",
        name="CodeLlama-7B-Instruct",
        family="CodeLlama",
        params_b=6.7,
        description="Классическая модель Meta для кода; совместима со старыми движками.",
        purpose="Генерация кода, заполнение середины, legacy-проекты.",
        license="Llama 2 Community License",
        license_url="https://huggingface.co/meta-llama/CodeLlama-7b-Instruct-hf/blob/main/LICENSE",
        repo="TheBloke/CodeLlama-7B-Instruct-GGUF",
        context_window=16384,
        layers=32,
        kv_heads=32,
        head_dim=128,
        tags=("coder", "legacy", "medium"),
        variants=(
            ModelVariant(
                "Q4_K_M",
                "codellama-7b-instruct.Q4_K_M.gguf",
                f"{HF}/TheBloke/CodeLlama-7B-Instruct-GGUF/resolve/main/codellama-7b-instruct.Q4_K_M.gguf?download=true",
                4081095360,
                86,
            ),
        ),
        coding=72,
        reasoning=55,
        speed=70,
        quality=70,
    ),
)


def get_model(model_id: str) -> LocalModelSpec | None:
    target = (model_id or "").strip().lower()
    for spec in LOCAL_MODEL_CATALOG:
        if spec.id.lower() == target or spec.name.lower() == target:
            return spec
    return None


def catalog_payload() -> list[dict[str, Any]]:
    payload = []
    for spec in LOCAL_MODEL_CATALOG:
        item = spec.to_dict()
        item["default_quant"] = spec.default_variant().quant
        item["default_size_gb"] = spec.default_variant().size_gb
        payload.append(item)
    return payload


MODEL_BY_ID: dict[str, LocalModelSpec] = {spec.id: spec for spec in LOCAL_MODEL_CATALOG}
