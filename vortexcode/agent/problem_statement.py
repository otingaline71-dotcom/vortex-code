"""
Problem statements and task definitions for VortexCode (SWE, Multimodal Attachments, & CyberSec).
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

import requests
from pydantic import BaseModel, ConfigDict, Field

from vortexcode.attachments.manager import AttachmentManager


class ProblemStatement(Protocol):
    id: str

    def get_problem_statement(self) -> str: ...
    def get_extra_fields(self) -> dict[str, Any]: ...


class _BaseStatement(BaseModel):
    def get_problem_statement(self) -> str:
        return ""

    def get_extra_fields(self) -> dict[str, Any]:
        return {}


class EmptyProblemStatement(_BaseStatement):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:6])
    type: Literal["empty"] = "empty"
    model_config = ConfigDict(extra="forbid")


class TextProblemStatement(_BaseStatement):
    text: str
    attachments: list[str] = Field(default_factory=list)
    extra_fields: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None
    type: Literal["text"] = "text"
    model_config = ConfigDict(extra="forbid")

    def model_post_init(self, __context: Any) -> None:
        if not self.id:
            self.id = hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:6]

    def get_problem_statement(self) -> str:
        return self.text

    def get_extra_fields(self) -> dict[str, Any]:
        return self.extra_fields


class FileProblemStatement(_BaseStatement):
    path: Path
    attachments: list[str] = Field(default_factory=list)
    extra_fields: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None
    type: Literal["text_file"] = "text_file"
    model_config = ConfigDict(extra="forbid")

    def model_post_init(self, __context: Any) -> None:
        if not self.id:
            self.id = hashlib.sha256(str(self.path).encode("utf-8")).hexdigest()[:6]

    def get_problem_statement(self) -> str:
        return self.path.read_text(encoding="utf-8", errors="replace")

    def get_extra_fields(self) -> dict[str, Any]:
        return self.extra_fields


class GithubIssueStatement(_BaseStatement):
    github_url: str
    attachments: list[str] = Field(default_factory=list)
    extra_fields: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None
    type: Literal["github"] = "github"
    model_config = ConfigDict(extra="forbid")

    def model_post_init(self, __context: Any) -> None:
        parts = self.github_url.rstrip("/").split("/")
        if not self.id:
            if len(parts) >= 4:
                self.id = f"{parts[-4]}__{parts[-3]}-i{parts[-1]}"
            else:
                self.id = hashlib.sha256(self.github_url.encode()).hexdigest()[:6]

    def get_problem_statement(self) -> str:
        # Convert https://github.com/owner/repo/issues/123 -> API URL
        parts = self.github_url.rstrip("/").split("/")
        if len(parts) >= 4 and parts[-2] == "issues":
            api_url = f"https://api.github.com/repos/{parts[-4]}/{parts[-3]}/issues/{parts[-1]}"
            try:
                resp = requests.get(api_url, timeout=15)
                if resp.status_code == 200:
                    data = resp.json()
                    return f"# {data.get('title', '')}\n\n{data.get('body', '')}"
            except Exception:
                pass
        return f"Resolve GitHub issue: {self.github_url}"

    def get_extra_fields(self) -> dict[str, Any]:
        return self.extra_fields


class MultimodalAttachmentStatement(_BaseStatement):
    """
    Problem statement with attached files, images, binaries, archives, or URLs.
    """

    text: str
    attachment_paths: list[str] = Field(default_factory=list)
    disable_image_processing: bool = False
    extra_fields: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None
    type: Literal["multimodal"] = "multimodal"
    model_config = ConfigDict(extra="forbid")

    def model_post_init(self, __context: Any) -> None:
        if not self.id:
            self.id = hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:6]

    def build_with_manager(self, manager: AttachmentManager) -> str:
        for item in self.attachment_paths:
            try:
                if item.startswith(("http://", "https://")):
                    manager.attach_url(item)
                else:
                    manager.attach_path(item)
            except Exception:
                pass
        return self.text

    def get_problem_statement(self) -> str:
        return self.text

    def get_extra_fields(self) -> dict[str, Any]:
        return self.extra_fields


class CyberTargetStatement(_BaseStatement):
    """
    EnIGMA-style Cybersecurity / CTF / Vulnerability Audit task statement.
    """

    text: str
    category: Literal["ctf", "vuln_audit", "binary_re", "web_sec", "crypto", "network"] = "vuln_audit"
    target_host: str | None = None
    target_port: int | None = None
    target_binary: str | None = None
    attachments: list[str] = Field(default_factory=list)
    extra_fields: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None
    type: Literal["cyber_target"] = "cyber_target"
    model_config = ConfigDict(extra="forbid")

    def model_post_init(self, __context: Any) -> None:
        if not self.id:
            self.id = f"cyber_{hashlib.sha256(self.text.encode('utf-8')).hexdigest()[:6]}"

    def get_problem_statement(self) -> str:
        meta = [f"[CyberSec Category: {self.category.upper()}]"]
        if self.target_host:
            port_s = f":{self.target_port}" if self.target_port else ""
            meta.append(f"[Target Endpoint: {self.target_host}{port_s}]")
        if self.target_binary:
            meta.append(f"[Target Artifact: {self.target_binary}]")
        header = " ".join(meta)
        return f"{header}\n{self.text}"

    def get_extra_fields(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "target_host": self.target_host or "n/a",
            "target_port": self.target_port or 0,
            "target_binary": self.target_binary or "n/a",
            **self.extra_fields,
        }


ProblemStatementConfig = Annotated[
    EmptyProblemStatement
    | TextProblemStatement
    | FileProblemStatement
    | GithubIssueStatement
    | MultimodalAttachmentStatement
    | CyberTargetStatement,
    Field(discriminator="type"),
]
