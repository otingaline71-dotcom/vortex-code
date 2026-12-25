"""Configuration loading for local and SSH MCP servers."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from vortexcode import REPO_ROOT

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def repl(match: re.Match[str]) -> str:
            name = match.group(1)
            default = match.group(2) or ""
            return os.environ.get(name, default)

        return _ENV_RE.sub(repl, value)
    if isinstance(value, list):
        return [expand_env(item) for item in value]
    if isinstance(value, dict):
        return {str(k): expand_env(v) for k, v in value.items()}
    return value


def _writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def mcp_state_dir() -> Path:
    override = (os.environ.get("VORTEX_MCP_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    candidates = [
        REPO_ROOT / ".vortex_memory" / "mcp",
        Path.home() / ".local" / "share" / "vortexcode" / "mcp",
    ]
    for candidate in candidates:
        if _writable(candidate):
            return candidate
    return candidates[-1]


def runtime_config_file() -> Path:
    return mcp_state_dir() / "servers.json"


def self_mcp_config() -> dict[str, Any]:
    """Describe a local MCP server that VortexCode runs for itself (stdio)."""

    pythonpath = str(REPO_ROOT / "src")
    existing = os.environ.get("PYTHONPATH", "").strip()
    if existing and pythonpath not in existing.split(os.pathsep):
        pythonpath = pythonpath + os.pathsep + existing
    return {
        "transport": "stdio",
        "command": [sys.executable, "-m", "vortexcode.mcp.remote_server"],
        "env": {
            "PYTHONPATH": pythonpath,
            "VORTEX_REMOTE_WORKSPACE": str(REPO_ROOT),
            "PYTHONUNBUFFERED": "1",
        },
        "timeout": 20,
        "enabled": True,
    }


def ensure_self_mcp_config() -> Path | None:
    """Create/update the runtime MCP config with a self-hosted server entry."""

    if (os.environ.get("VORTEX_MCP_CONFIG") or "").strip():
        return None
    path = runtime_config_file()
    doc = _read_document(path) if path.is_file() else {}
    servers = doc.get("servers")
    if not isinstance(servers, dict):
        servers = {}
    self_cfg = self_mcp_config()
    if servers.get("vortex-self") == self_cfg:
        return path
    servers["vortex-self"] = self_cfg
    payload = {"updated_at": time.time(), "servers": servers}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError:
        return None


def _read_document(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml

            raw = yaml.safe_load(text) or {}
        except Exception:
            return {}
    else:
        try:
            raw = json.loads(text)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _normalize_server(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(raw or {})
    transport = str(cfg.get("transport") or "").strip().lower()
    if not transport:
        transport = "ssh" if cfg.get("ssh_host") else "stdio"
    cfg["name"] = str(name)
    cfg["transport"] = transport
    cfg["enabled"] = bool(cfg.get("enabled", True))
    if "ssh_host" in cfg:
        cfg["ssh_host"] = str(cfg.get("ssh_host") or "").strip()
    if "remote_command" in cfg:
        cfg["remote_command"] = str(cfg.get("remote_command") or "").strip()
    if "command" in cfg and not isinstance(cfg["command"], (str, list)):
        cfg.pop("command", None)
    try:
        cfg["timeout"] = max(2.0, min(float(cfg.get("timeout", 25.0)), 180.0))
    except (TypeError, ValueError):
        cfg["timeout"] = 25.0
    if not isinstance(cfg.get("ssh_options"), list):
        options = cfg.get("ssh_options")
        cfg["ssh_options"] = [str(options)] if options else []
    if not isinstance(cfg.get("args"), list):
        args = cfg.get("args")
        cfg["args"] = [str(args)] if args else []
    if not isinstance(cfg.get("env"), dict):
        cfg["env"] = {}
    return expand_env(cfg)


def load_server_configs() -> dict[str, dict[str, Any]]:
    """Load base YAML config plus runtime JSON overrides."""

    explicit = (os.environ.get("VORTEX_MCP_CONFIG") or "").strip()
    servers: dict[str, dict[str, Any]] = {}
    sources: list[Path] = []
    if explicit:
        sources.append(Path(explicit).expanduser())
    else:
        try:
            ensure_self_mcp_config()
        except Exception:
            pass
        sources.extend([REPO_ROOT / "config" / "mcp.yaml", runtime_config_file()])
    for path in sources:
        doc = _read_document(path)
        section = doc.get("servers") if isinstance(doc.get("servers"), dict) else doc.get("mcpServers")
        if not isinstance(section, dict):
            continue
        for name, raw in section.items():
            if isinstance(raw, dict):
                servers[str(name)] = _normalize_server(str(name), raw)
    return servers
