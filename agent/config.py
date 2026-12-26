"""Configuration loading for the Python OpenCode port.

Provenance: behaviour adapted from OpenCode's config discovery and provider
settings (MIT licence, https://github.com/sst/opencode, commit 7494995):

- packages/core/src/config.ts
- packages/core/src/config/discovery.ts
- packages/core/src/provider.ts

Secrets are never stored in this module's configuration file.  API keys are
read only from environment variables and are excluded from repr/log output.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(RuntimeError):
    """Raised when configuration cannot be loaded or validated."""


def default_session_dir() -> Path:
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.getenv("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "opencode-agent"


def default_config_path() -> Path:
    explicit = os.getenv("AGENT_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    if os.name == "nt":
        base = Path(os.getenv("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "opencode-agent" / "config.json"


# env variable name -> default OpenAI-compatible base URL for that provider
_KEY_ENVIRONMENTS: tuple[tuple[str, str], ...] = (
    ("AGENT_API_KEY", ""),
    ("OPENAI_API_KEY", "https://api.openai.com/v1"),
    ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1"),
    ("DEEPSEEK_API_KEY", "https://api.deepseek.com/v1"),
    ("GROQ_API_KEY", "https://api.groq.com/openai/v1"),
    ("OPENCODE_API_KEY", ""),
)


def _load_config_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in {".yaml", ".yml"}:
            try:
                import yaml  # type: ignore[import-not-found]
            except ImportError as exc:
                raise ConfigError(
                    f"PyYAML is required to read {path}; use JSON or install pyyaml"
                ) from exc
            raw = yaml.safe_load(text) or {}
        else:
            raw = json.loads(text)
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(f"Unable to read config file {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Config file {path} must contain an object")
    nested = raw.get("agent")
    if isinstance(nested, dict):
        merged = dict(raw)
        merged.pop("agent", None)
        merged.update(nested)
        return merged
    return raw


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class AgentConfig:
    workspace: Path = field(default_factory=lambda: Path.cwd())
    model: str = ""
    base_url: str = "https://api.openai.com/v1"
    api_key: str = field(default="", repr=False)
    api_key_env: str = ""
    timeout: float = 90.0
    max_steps: int = 20
    max_output_chars: int = 30_000
    allow_external_paths: bool = False
    session_dir: Path = field(default_factory=default_session_dir)
    temperature: float = 0.2
    max_tokens: int | None = None

    def redacted(self) -> dict[str, Any]:
        """Return a safe representation that never exposes the API key."""
        return {
            "workspace": str(self.workspace),
            "model": self.model or "<not set>",
            "base_url": self.base_url,
            "api_key": "<set>" if self.api_key else "<missing>",
            "api_key_env": self.api_key_env or "<none>",
            "timeout": self.timeout,
            "max_steps": self.max_steps,
            "max_output_chars": self.max_output_chars,
            "allow_external_paths": self.allow_external_paths,
            "session_dir": str(self.session_dir),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }

    @classmethod
    def from_env(
        cls,
        *,
        workspace: str | Path | None = None,
        model: str | None = None,
        base_url: str | None = None,
        api_key_env: str | None = None,
        session_dir: str | Path | None = None,
        max_steps: int | None = None,
        max_output_chars: int | None = None,
        allow_external_paths: bool | None = None,
        timeout: float | None = None,
    ) -> "AgentConfig":
        file_path = default_config_path()
        data = _load_config_file(file_path)

        ws_value = workspace or data.get("workspace") or os.getenv("AGENT_WORKSPACE") or Path.cwd()
        ws = Path(ws_value).expanduser()
        try:
            ws = ws.resolve(strict=False)
        except OSError:
            ws = ws.absolute()

        env_name = str(
            api_key_env
            if api_key_env is not None
            else (os.getenv("AGENT_API_KEY_ENV") or data.get("api_key_env") or "")
        ).strip()
        key = ""
        provider_default_url = ""
        if env_name:
            key = os.getenv(env_name, "").strip()
        else:
            for candidate_env, default_url in _KEY_ENVIRONMENTS:
                value = os.getenv(candidate_env, "").strip()
                if value:
                    env_name = candidate_env
                    key = value
                    provider_default_url = default_url
                    break

        model_value = model if model is not None else (
            data.get("model") or os.getenv("AGENT_MODEL") or os.getenv("OPENAI_MODEL") or os.getenv("OPENCODE_MODEL") or ""
        )
        base_value = base_url if base_url is not None else (
            data.get("base_url") or os.getenv("AGENT_BASE_URL") or os.getenv("OPENAI_BASE_URL") or provider_default_url or "https://api.openai.com/v1"
        )

        try:
            steps = int(max_steps if max_steps is not None else (data.get("max_steps") or os.getenv("AGENT_MAX_STEPS") or 20))
            output_chars = int(
                max_output_chars
                if max_output_chars is not None
                else (data.get("max_output_chars") or os.getenv("AGENT_MAX_OUTPUT_CHARS") or 30_000)
            )
            timeout_value = float(
                timeout if timeout is not None else (data.get("timeout") or os.getenv("AGENT_TIMEOUT") or 90.0)
            )
            temperature = float(data.get("temperature", 0.2))
            max_tokens_raw = data.get("max_tokens")
            max_tokens = int(max_tokens_raw) if max_tokens_raw not in (None, "") else None
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"Invalid numeric configuration value: {exc}") from exc

        if steps < 1:
            raise ConfigError("max_steps must be >= 1")
        if output_chars < 256:
            raise ConfigError("max_output_chars must be >= 256")

        external_raw = (
            allow_external_paths
            if allow_external_paths is not None
            else (data.get("allow_external_paths", os.getenv("AGENT_ALLOW_EXTERNAL_PATHS", "")))
        )
        session_value = session_dir or data.get("session_dir") or os.getenv("AGENT_SESSION_DIR") or default_session_dir()
        session_path = Path(session_value).expanduser()

        return cls(
            workspace=ws,
            model=str(model_value).strip(),
            base_url=str(base_value).strip().rstrip("/"),
            api_key=key,
            api_key_env=env_name,
            timeout=timeout_value,
            max_steps=steps,
            max_output_chars=output_chars,
            allow_external_paths=_as_bool(external_raw),
            session_dir=session_path,
            temperature=temperature,
            max_tokens=max_tokens,
        )
