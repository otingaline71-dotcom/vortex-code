"""OpenAI-compatible chat-completions provider.

Provenance: adapted from OpenCode's provider/AI SDK layer under the MIT licence,
https://github.com/sst/opencode, commit 7494995:

- packages/core/src/provider.ts
- packages/core/src/aisdk.ts
- packages/ai/src/*

The port keeps the OpenAI-compatible `messages` + `tools` protocol and
function-calling shape, but uses the Python project's `requests` dependency.
API keys are passed only from environment-backed configuration and are never
included in error messages or repr output.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

try:
    import requests
except ImportError:  # pragma: no cover - project requirements include requests
    requests = None  # type: ignore[assignment]


class ProviderError(RuntimeError):
    """Raised when the LLM provider cannot return a response."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str

    def to_openai(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }


@dataclass
class AssistantMessage:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)

    def to_openai(self) -> dict[str, Any]:
        data: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            data["tool_calls"] = [call.to_openai() for call in self.tool_calls]
        return data


class Provider(Protocol):
    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AssistantMessage:
        """Return one assistant message for the supplied conversation."""


class OpenAICompatibleProvider:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout: float = 90.0,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        max_retries: int = 2,
    ) -> None:
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.max_retries = max(0, int(max_retries))
        if requests is not None:
            self._session = requests.Session()
        else:
            self._session = None

    def __repr__(self) -> str:
        return (
            f"OpenAICompatibleProvider(model={self.model!r}, base_url={self.base_url!r}, "
            f"api_key={'<set>' if self._api_key else '<missing>'})"
        )

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _sanitize(self, text: str) -> str:
        if self._api_key:
            return text.replace(self._api_key, "***")
        return text

    def _error_from_response(self, response: Any) -> str:
        body = ""
        try:
            raw = response.text or ""
            body = raw[:500]
        except Exception:
            body = ""
        body = self._sanitize(body)
        return f"Provider returned HTTP {response.status_code}" + (f": {body}" if body else "")

    def _retry_delay(self, attempt: int, response: Any | None = None) -> float:
        if response is not None:
            header = getattr(response, "headers", {}).get("Retry-After")
            try:
                if header is not None:
                    return min(5.0, max(0.0, float(header)))
            except (TypeError, ValueError):
                pass
        return min(2.0, 0.35 * (2**attempt))

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AssistantMessage:
        if not self.model:
            raise ProviderError("Model is not configured")
        if not self._api_key:
            raise ProviderError("API key is not configured")
        if requests is None:
            raise ProviderError("Python package 'requests' is required for the OpenAI provider")

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        last_error = "Provider request failed"
        for attempt in range(self.max_retries + 1):
            response = None
            try:
                response = self._session.post(
                    self._endpoint(),
                    headers=headers,
                    json=payload,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_error = self._sanitize(f"Network error calling provider: {type(exc).__name__}: {exc}")
                if attempt < self.max_retries:
                    time.sleep(self._retry_delay(attempt))
                    continue
                raise ProviderError(last_error) from exc

            status = int(response.status_code)
            if status == 429 or 500 <= status < 600:
                last_error = self._error_from_response(response)
                if attempt < self.max_retries:
                    time.sleep(self._retry_delay(attempt, response))
                    continue
                raise ProviderError(last_error)

            if status < 200 or status >= 300:
                raise ProviderError(self._error_from_response(response))

            try:
                data = response.json()
            except ValueError as exc:
                raise ProviderError("Provider returned invalid JSON") from exc
            choices = data.get("choices") if isinstance(data, dict) else None
            if not choices:
                raise ProviderError("Provider response has no choices")
            message = choices[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, list):
                content = "".join(
                    str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content
                )
            elif content is None:
                content = ""
            elif not isinstance(content, str):
                content = str(content)

            tool_calls: list[ToolCall] = []
            raw_calls = message.get("tool_calls") or []
            if isinstance(raw_calls, list):
                for index, raw_call in enumerate(raw_calls):
                    if not isinstance(raw_call, dict):
                        continue
                    function = raw_call.get("function") or {}
                    name = str(function.get("name") or raw_call.get("name") or "").strip()
                    if not name:
                        continue
                    arguments = function.get("arguments")
                    if arguments is None:
                        arguments = "{}"
                    elif not isinstance(arguments, str):
                        arguments = json.dumps(arguments, ensure_ascii=False)
                    call_id = str(raw_call.get("id") or f"call_{index}_{uuid.uuid4().hex[:8]}")
                    tool_calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
            return AssistantMessage(content=content, tool_calls=tool_calls)

        raise ProviderError(last_error)


class MockProvider:
    """Deterministic offline provider used only for smoke tests/tests.

    It issues real `read` and `glob` tool calls through the same agent loop
    and builds its final answer from the actual tool outputs.  It is not an
    LLM and must not be presented as a real model response.
    """

    def __init__(self) -> None:
        self.model = "mock-offline"

    def __repr__(self) -> str:
        return "MockProvider(offline deterministic smoke provider)"

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AssistantMessage:
        has_tool_result = any(message.get("role") == "tool" for message in messages)
        if not has_tool_result:
            return AssistantMessage(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_read_readme",
                        name="read",
                        arguments=json.dumps(
                            {"path": "README.md", "offset": 1, "limit": 2000}, ensure_ascii=False
                        ),
                    ),
                    ToolCall(
                        id="call_glob_files",
                        name="glob",
                        arguments=json.dumps(
                            {"pattern": "**/*", "limit": 80, "hidden": False}, ensure_ascii=False
                        ),
                    ),
                ],
            )

        trailing: list[dict[str, Any]] = []
        for message in reversed(messages):
            if message.get("role") != "tool":
                break
            trailing.append(message)
        trailing.reverse()

        read_text = ""
        glob_text = ""
        for message in trailing:
            name = str(message.get("name") or "")
            content = str(message.get("content") or "")
            if name in {"read", "read_file"}:
                read_text = content
            elif name in {"glob", "glob_files"}:
                glob_text = content

        read_lines = read_text.splitlines()
        excerpt: list[str] = []
        for line in read_lines[:10]:
            cleaned = re.sub(r"^\d+:\s?", "", line)
            if cleaned.strip():
                excerpt.append(cleaned)
        files = [
            line.strip()
            for line in glob_text.splitlines()
            if line.strip() and not line.startswith("(") and line.strip() != "No files found"
        ]

        parts: list[str] = []
        if read_text.startswith("Error:"):
            parts.append(f"Не удалось прочитать README.md: {read_text}")
        else:
            parts.append(f"README.md прочитан через инструмент read ({len(read_lines)} строк в выдаче).")
            if excerpt:
                parts.extend(["", "Фрагмент README.md:", *excerpt])
        parts.extend(["", f"Файлы проекта через glob (показано {len(files)}):"])
        if files:
            parts.extend(files)
        else:
            parts.append(glob_text or "(список файлов пуст)")
        parts.extend(
            [
                "",
                "[smoke] Провайдер: MockProvider (детерминированный оффлайн-тест; реальный LLM не вызывался).",
            ]
        )
        return AssistantMessage(content="\n".join(parts), tool_calls=[])
