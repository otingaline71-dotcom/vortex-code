"""Remove agent-internal labels and leaked system rules from user-facing output."""

from __future__ import annotations

import re

TOOL_COMMANDS = {
    "write_file", "create_file", "save_file", "edit", "insert", "str_replace_editor",
    "open", "submit", "exit_forfeit", "forfeit", "sandbox_test", "harness_verify",
    "make_docx", "make_xlsx", "make_pptx", "make_csv", "make_pdf", "write_docx",
    "make_slides", "pdf_merge", "pdf_split", "pdf_extract", "pdf_remove", "pdf_rotate",
    "pdf_annotate", "pdf_to_docx", "docx_to_pdf", "office_convert", "read_document",
    "verify_output", "find_file", "search_file", "search_dir", "filemap", "cd",
    "attach_file", "list_attachments", "session_open", "session_send", "session_read",
    "session_close", "web_search", "web_read", "web_check", "web_download",
    "vuln_scan", "flag_scan", "binary_inspect", "crypto_codec", "http_probe", "port_scan",
    "inherit_apply", "inherit_subclass", "inherit_repair", "delegate", "orchestrate",
    "repo_clone", "repo_status", "repo_files", "repo_pull", "repo_install",
    "repo_test", "repo_context", "repo_open", "editor_open",
}

_SERVICE_EXACT = re.compile(r"^\s*(?:DISCUSSION|THOUGHT|OBSERVATION|КОММЕНТАРИЙ|COMMENT)\s*:?\s*$", re.IGNORECASE)
_SERVICE_PREFIX = re.compile(r"^\s*(?:DISCUSSION|THOUGHT)\s*:?\s+", re.IGNORECASE)
_OBSERVATION_PREFIX = re.compile(r"^\s*OBSERVATION\s*:?", re.IGNORECASE)
_SYSTEM_RULE = re.compile(
    r"^\s*(?:"
    r"Ты\s*[—-]\s*VortexCode"
    r"|ГЛАВНОЕ ПРАВИЛО|ГЛАВНЫЕ ПРАВИЛА|ПРАВИЛО СКОРОСТИ"
    r"|Никогда не отправляй|Все новые пользовательские файлы"
    r"|После каждого `?write_file`?|Если песочница показала"
    r"|Пиши полный|Отвечай на русском языке|Учитывай всю предыдущую"
    r"|КОММЕНТАРИЙ\s*:|COMMENT\s*:"
    r"|##?\s*СИСТЕМ|<system|Рабочая папка:|ЗАПРОС:|ЗАДАЧА НА КОД:"
    r"|\(Open file:|\(Current directory:|vortex-\$"
    r")",
    re.IGNORECASE,
)
_FENCE = re.compile(r"^\s*```([A-Za-z0-9_+-]*)\s*$")


def _first_word(text: str) -> str:
    parts = (text or "").strip().split()
    return parts[0].lower() if parts else ""


def _is_tool_command(line: str) -> bool:
    return _first_word(line) in TOOL_COMMANDS


def _drop_outside(line: str, comment_block: list[bool]) -> str | None:
    if comment_block[0]:
        if not line.strip():
            comment_block[0] = False
            return None
        if line.lstrip().startswith(("-", "•", "*")) or _SYSTEM_RULE.match(line):
            return None
        comment_block[0] = False
    if _SERVICE_EXACT.match(line):
        if "КОММЕНТАРИЙ" in line.upper() or "COMMENT" in line.upper():
            comment_block[0] = True
        return None
    if _OBSERVATION_PREFIX.match(line):
        return None
    if _SYSTEM_RULE.match(line):
        return None
    return _SERVICE_PREFIX.sub("", line)


def contains_tool_command(text: str) -> bool:
    """True when the text has a fenced block starting with a harness tool command."""

    in_fence = False
    seen_content = False
    for line in (text or "").splitlines():
        if _FENCE.match(line):
            if not in_fence:
                in_fence = True
                seen_content = False
            else:
                in_fence = False
                seen_content = False
            continue
        if in_fence and line.strip():
            if not seen_content:
                seen_content = True
                if _is_tool_command(line):
                    return True
    return False


def clean_model_text(text: str, suppress_tool_fences: bool = True) -> str:
    """Strip service labels, leaked system rules and (optionally) tool-command fences."""

    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    output: list[str] = []
    in_fence = False
    suppress_fence = False
    fence_opened = False
    fence_first_nonempty = False
    opener = "```"
    comment_block = [False]
    for line in lines:
        fence = _FENCE.match(line)
        if fence:
            if not in_fence:
                in_fence = True
                suppress_fence = False
                fence_opened = False
                fence_first_nonempty = False
                opener = line.strip()
                continue
            in_fence = False
            if not suppress_fence:
                output.append(line.strip())
            suppress_fence = False
            continue
        if in_fence:
            if suppress_fence:
                continue
            if not fence_first_nonempty:
                if not line.strip():
                    continue
                fence_first_nonempty = True
                if suppress_tool_fences and _is_tool_command(line):
                    suppress_fence = True
                    continue
            if not fence_opened:
                output.append(opener)
                fence_opened = True
            output.append(line)
            continue
        rendered = _drop_outside(line, comment_block)
        if rendered is not None:
            output.append(rendered)
    if in_fence and fence_opened and not suppress_fence:
        output.append("```")
    return "\n".join(output).strip()


class StreamSanitizer:
    """Line-buffered sanitizer used while a model streams its answer."""

    def __init__(self) -> None:
        self.buffer = ""
        self.in_fence = False
        self.suppress_fence = False
        self.fence_opened = False
        self.fence_first_nonempty = False
        self.opener = "```"
        self.comment_block = [False]

    def feed(self, chunk: str) -> str:
        self.buffer += (chunk or "").replace("\r\n", "\n").replace("\r", "\n")
        emitted: list[str] = []
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            rendered = self._line(line)
            if rendered is not None:
                emitted.append(rendered + "\n")
        return "".join(emitted)

    def finish(self) -> str:
        remaining = self.buffer
        self.buffer = ""
        rendered = self._line(remaining) if remaining else None
        tail = (rendered + "\n") if rendered is not None else ""
        if self.in_fence and self.fence_opened and not self.suppress_fence:
            tail += "```\n"
        return tail

    def _line(self, line: str) -> str | None:
        fence = _FENCE.match(line)
        if fence:
            if not self.in_fence:
                self.in_fence = True
                self.suppress_fence = False
                self.fence_opened = False
                self.fence_first_nonempty = False
                self.opener = line.strip()
                return None
            self.in_fence = False
            if self.suppress_fence:
                self.suppress_fence = False
                return None
            return line.strip()
        if self.in_fence:
            if self.suppress_fence:
                return None
            if not self.fence_first_nonempty:
                if not line.strip():
                    return None
                self.fence_first_nonempty = True
                if _is_tool_command(line):
                    self.suppress_fence = True
                    return None
            if not self.fence_opened:
                self.fence_opened = True
                return self.opener + "\n" + line
            return line
        return _drop_outside(line, self.comment_block)
