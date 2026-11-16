"""
History processors for VortexCode Agent Harness.

Includes:
- DefaultHistoryProcessor
- LastNObservations (SWE-agent classic observation elision)
- ImageParsingHistoryProcessor (Multimodal base64 markdown -> OpenAI image_url blocks)
- EnigmaSummarizerHistoryProcessor (EnIGMA context compaction for long CTF/SecOps runs)
- CacheControlHistoryProcessor
"""

from __future__ import annotations

import copy
import re
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from vortexcode.types import History, HistoryItem


class AbstractHistoryProcessor(Protocol):
    def __call__(self, history: History) -> History:
        ...


def _get_text(entry: HistoryItem) -> str:
    content = entry.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if part.get("type") == "text")
    return str(content)


def _set_text(entry: HistoryItem, text: str) -> None:
    if isinstance(entry.get("content"), list):
        entry["content"] = [{"type": "text", "text": text}]
    else:
        entry["content"] = text


class DefaultHistoryProcessor(BaseModel):
    type: Literal["default"] = "default"
    model_config = ConfigDict(extra="forbid")

    def __call__(self, history: History) -> History:
        return history


class LastNObservations(BaseModel):
    """Elides all but the last `n` environment observations to save local LLM context window."""

    type: Literal["last_n_observations"] = "last_n_observations"
    n: int = 5
    polling: int = 1
    model_config = ConfigDict(extra="forbid")

    def __call__(self, history: History) -> History:
        if self.n <= 0:
            return history
        new_hist = copy.deepcopy(history)
        obs_indices = [
            idx
            for idx, item in enumerate(new_hist)
            if item.get("message_type") == "observation" and idx > 1
        ]
        if len(obs_indices) <= self.n:
            return new_hist

        to_elide = obs_indices[: -(self.n)]
        for idx in to_elide:
            tags = new_hist[idx].get("tags") or []
            if "keep_output" in tags:
                continue
            old_text = _get_text(new_hist[idx])
            n_lines = len(old_text.splitlines())
            _set_text(new_hist[idx], f"Old environment output: ({n_lines} lines omitted)")
        return new_hist


class ImageParsingHistoryProcessor(BaseModel):
    """
    Parses embedded base64 markdown images `![alt](data:image/png;base64,...)` inside
    observations/attachments and converts them into structured multimodal content blocks.
    """

    type: Literal["image_parsing"] = "image_parsing"
    pattern: re.Pattern = Field(
        default=re.compile(r"!\[([^\]]*)\]\((data:image/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+)\)"),
        exclude=True,
    )

    def __call__(self, history: History) -> History:
        new_hist = copy.deepcopy(history)
        for entry in new_hist:
            if entry.get("role") not in ("user", "tool"):
                continue
            content = entry.get("content")
            if not isinstance(content, str):
                continue
            matches = list(self.pattern.finditer(content))
            if not matches:
                continue
            segments: list[dict[str, Any]] = []
            last_end = 0
            for m in matches:
                before = content[last_end : m.start()]
                if before.strip():
                    segments.append({"type": "text", "text": before})
                alt_text = m.group(1) or "attached_image"
                data_uri = m.group(2)
                segments.append({"type": "text", "text": f"[Image: {alt_text}]"})
                segments.append({"type": "image_url", "image_url": {"url": data_uri}})
                last_end = m.end()
            tail = content[last_end:]
            if tail.strip():
                segments.append({"type": "text", "text": tail})
            if segments:
                entry["content"] = segments
        return new_hist


class EnigmaSummarizerHistoryProcessor(BaseModel):
    """
    EnIGMA-inspired history compactor for long offensive/defensive cybersecurity runs.
    Compresses older action/observation pairs into a structured tactical summary checkpoint
    when history length exceeds `max_entries`.
    """

    type: Literal["enigma_summarizer"] = "enigma_summarizer"
    max_entries: int = 24
    keep_recent: int = 10
    model_config = ConfigDict(extra="forbid")

    def __call__(self, history: History) -> History:
        if len(history) <= self.max_entries:
            return history
        new_hist = copy.deepcopy(history)
        head = new_hist[:2]  # system + instance prompt
        middle = new_hist[2 : -self.keep_recent]
        tail = new_hist[-self.keep_recent :]

        bullet_points: list[str] = ["[EnIGMA Tactical Checkpoint — Earlier Steps Summary]:"]
        step_no = 1
        for item in middle:
            if item.get("role") == "assistant":
                act = item.get("action") or _get_text(item)[:80]
                bullet_points.append(f"  - Step {step_no} Action: `{act.strip()}`")
                step_no += 1
            elif item.get("message_type") == "observation":
                obs = _get_text(item).strip().splitlines()
                first_line = obs[0][:100] if obs else "empty"
                bullet_points.append(f"    Result ({len(obs)} lines): {first_line}")

        summary_item: HistoryItem = {
            "role": "user",
            "content": "\n".join(bullet_points),
            "message_type": "summarizer",
        }
        return [*head, summary_item, *tail]


class CacheControlHistoryProcessor(BaseModel):
    type: Literal["cache_control"] = "cache_control"
    last_n_messages: int = 2
    model_config = ConfigDict(extra="forbid")

    def __call__(self, history: History) -> History:
        return history


HistoryProcessor = Annotated[
    DefaultHistoryProcessor
    | LastNObservations
    | ImageParsingHistoryProcessor
    | EnigmaSummarizerHistoryProcessor
    | CacheControlHistoryProcessor,
    Field(discriminator="type"),
]
