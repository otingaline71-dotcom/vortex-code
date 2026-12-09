"""Secret masking for logs, tool observations, trajectories and API output."""

from __future__ import annotations

import re

_PRIVATE_RE = re.compile(r"<private>[\s\S]*?</private>", re.IGNORECASE)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_CONNECTION_RE = re.compile(
    r"(?i)\b(postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps|mssql|clickhouse)://([^\s'\"<>]+)"
)
_ENV_SECRET_RE = re.compile(
    r"(?im)^(\s*[A-Z0-9_]*(?:API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE[_-]?KEY|"
    r"COOKIE|CLIENT[_-]?SECRET|ACCESS[_-]?KEY|REFRESH[_-]?TOKEN|DATABASE[_-]?URL|DSN)"
    r"[A-Z0-9_]*\s*=\s*)(.+)$"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api_key|apikey|access_token|refresh_token|token|key|secret|password)=)([^&\s#\"']+)"
)
_JSON_SECRET_RE = re.compile(
    r'(?i)("(?:api[_-]?key|token|access_token|refresh_token|secret|password|client[_-]?secret|access[_-]?key)"\s*:\s*")([^"]*)(")'
)
_HEADER_SECRET_RE = re.compile(
    r"(?i)((?:authorization|cookie|x-api-key|x-auth-token|x-access-token)\s*:\s*)([^\n\r]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9\-._~+/=]{12,})")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_TOKEN_RE = re.compile(
    r"\b(?:sk-proj-|sk-|gsk_|xai-|hf_|ghp_|gho_|ghu_|github_pat_|glpat-|"
    r"AIza|AKIA|ASIA|xox[baprs]-)[A-Za-z0-9_\-]{8,}\b"
)

_TOKEN_PREFIXES = (
    "sk-proj-",
    "sk-",
    "gsk_",
    "xai-",
    "hf_",
    "ghp_",
    "gho_",
    "ghu_",
    "github_pat_",
    "glpat-",
    "AIza",
    "AKIA",
    "ASIA",
    "xoxb-",
    "xoxa-",
    "xoxp-",
    "xoxr-",
    "xoxs-",
)


def mask_secret(value: str) -> str:
    """Mask a secret while retaining a short recognisable prefix."""

    if not value:
        return "***REDACTED***"
    if len(value) <= 8:
        return "***REDACTED***"
    return f"{value[:4]}***REDACTED***"


def _mask_token(match: re.Match[str]) -> str:
    token = match.group(0)
    for prefix in _TOKEN_PREFIXES:
        if token.startswith(prefix):
            return f"{prefix}***REDACTED***"
    return "***REDACTED***"


def redact_secrets(text: str, enabled: bool = True) -> str:
    """Return text with private blocks, keys, tokens and credentials masked."""

    if not text or not enabled:
        return text or ""
    cleaned = _PRIVATE_RE.sub("[REDACTED_PRIVATE]", text)
    cleaned = _PRIVATE_KEY_RE.sub("***REDACTED_PRIVATE_KEY***", cleaned)
    cleaned = _CONNECTION_RE.sub(r"\1://***REDACTED***", cleaned)
    cleaned = _ENV_SECRET_RE.sub(r"\1***REDACTED***", cleaned)
    cleaned = _QUERY_SECRET_RE.sub(r"\1***REDACTED***", cleaned)
    cleaned = _JSON_SECRET_RE.sub(r"\1***REDACTED***\3", cleaned)
    cleaned = _HEADER_SECRET_RE.sub(r"\1***REDACTED***", cleaned)
    cleaned = _BEARER_RE.sub(r"\1***REDACTED***", cleaned)
    cleaned = _JWT_RE.sub("***REDACTED***", cleaned)
    cleaned = _TOKEN_RE.sub(_mask_token, cleaned)
    return cleaned
