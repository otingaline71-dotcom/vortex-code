"""
Parsers that extract (thought, action) from Language Model responses.

Supports:
- ThoughtActionParser (SWE-agent classic DISCUSSION + ```command```)
- FunctionCallingParser (OpenAI tool_calls with smart fallback for local Colab models)
- XMLThoughtActionParser (<thought>...</thought><command>...</command>)
- JsonParser
- ActionOnlyParser (for Human-in-the-loop mode)
- ActionParser
"""

from __future__ import annotations

import json
import re
import shlex
import textwrap
from abc import ABC, abstractmethod
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from vortexcode.exceptions import FormatError, FunctionCallingFormatError
from vortexcode.tools.commands import Command


_LEAKED_CMD_HINTS = (
    "write_file", "edit", "insert", "open", "read_document", "make_docx", "make_xlsx",
    "make_pptx", "make_csv", "make_pdf", "office_convert", "pdf_", "web_download",
    "web_check", "web_search", "web_read", "session_open", "session_send",
    "session_read", "session_close", "submit", "mkdir", "cp", "mv", "rm", "cd",
    "git", "curl", "wget", "unzip", "tar", "pip", "python", "ls", "cat", "unzip",
)


def _extract_leaked_toolcall(text: str) -> str | None:
    """Recover a command from non-standard <tool_call>/<shell>/<arg_key> XML leaks.

    Some models emit `{"name":"shell","arguments":{...}}` wrapped in XML tags
    instead of a ``` block. We salvage a real command so the step executes
    instead of being stored as a plain `submit` answer.
    """
    if not text or not re.search(r"<tool_call|<shell|<arg_key|<function_call|<invoke", text, re.IGNORECASE):
        return None

    # 1) JSON tool call inside <tool_call>...</tool_call>
    m = re.search(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(1))
            args = obj.get("arguments") if isinstance(obj, dict) else None
            if isinstance(args, dict):
                for key in ("command", "cmd", "shell", "action", "input", "path", "url"):
                    if args.get(key):
                        return str(args[key]).strip()
            if isinstance(obj, dict) and obj.get("name"):
                return str(obj["name"]).strip()
        except Exception:
            pass

    # 2) <shell>...</shell> or <function=shell>...</function>
    for tag in ("shell", "command", "cmd", "input", "invoke"):
        m = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.DOTALL | re.IGNORECASE)
        if m:
            val = re.sub(r"<[^>]+>", " ", m.group(1)).strip()
            if val:
                return val
    # 3) <arg_key>cmd</arg_key> ... <arg_value>value</arg_value> pairs
    keys = re.findall(r"<arg_key>(.*?)</arg_key>", text, re.DOTALL | re.IGNORECASE)
    vals = re.findall(r"<arg_value>(.*?)</arg_value>", text, re.DOTALL | re.IGNORECASE)
    for k, v in zip(keys, vals):
        if k.strip().lower() in ("command", "cmd", "shell", "action", "path", "url") and v.strip():
            return re.sub(r"<[^>]+>", " ", v).strip()

    # 4) Last resort: strip tags and find the first command-like token.
    stripped = re.sub(r"<[^>]+>", " ", text)
    tokens = stripped.split()
    for i, tok in enumerate(tokens):
        low = tok.strip("\"'<>:,.").lower()
        if low in _LEAKED_CMD_HINTS:
            return " ".join(tokens[i:]).strip()
    # 5) If a tag hаd a bare command after it (truncated XML), take trailing text.
    tail = re.search(r"<arg_key>(.*)$", text, re.DOTALL | re.IGNORECASE)
    if tail:
        val = re.sub(r"<[^>]+>", " ", tail.group(1)).strip()
        if val:
            return val
    return None


class AbstractParseFunction(ABC):
    @abstractmethod
    def __call__(self, model_response: dict[str, Any], commands: list[Command], strict: bool = False) -> tuple[str, str]:
        raise NotImplementedError

    @property
    def format_error_template(self) -> str:
        return textwrap.dedent(getattr(self, "error_message", "Invalid output format."))


class ActionOnlyParser(AbstractParseFunction, BaseModel):
    error_message: str = "No command found in response."
    type: Literal["action_only"] = "action_only"

    def __call__(self, model_response: dict[str, Any], commands: list[Command], strict: bool = False) -> tuple[str, str]:
        msg = (model_response.get("message") or "").strip()
        return "", msg


class ActionParser(AbstractParseFunction, BaseModel):
    error_message: str = (
        "The command you provided was not recognized. Specify a valid command from:\n{command_docs}"
    )
    type: Literal["action"] = "action"

    def __call__(self, model_response: dict[str, Any], commands: list[Command], strict: bool = False) -> tuple[str, str]:
        msg = (model_response.get("message") or "").strip()
        if msg.split():
            first = msg.split()[0]
            if not strict or first in {c.name for c in commands}:
                return msg, msg
        raise FormatError("First word in model response is not a valid command.")


_INLINE_FENCE_COMMANDS = {
    "write_file", "create_file", "save_file", "open", "edit", "insert", "str_replace_editor",
    "make_docx", "write_docx", "make_xlsx", "make_pptx", "make_pdf", "make_csv",
    "shell", "verify_output", "sandbox_test", "find_file", "filemap", "search_file",
    "search_dir", "read_document", "pdf_text", "pdf_merge", "pdf_split", "office_convert",
    "submit", "repo_clone", "repo_status", "repo_files", "repo_pull", "repo_install",
    "repo_test", "repo_context", "repo_open", "editor_open",
}


def normalize_malformed_fences(message: str) -> str:
    """Fix small-model output like ```make_docx "file.docx" (command on fence line)."""

    text = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", message or "")
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        match = re.match(r"^```([A-Za-z_][\w-]*)\s+(.+)$", stripped)
        if match and match.group(1).lower() in _INLINE_FENCE_COMMANDS:
            lines.append("```")
            lines.append(match.group(1) + " " + match.group(2).strip())
            continue
        lines.append(line)
    return "\n".join(lines)


class ThoughtActionParser(AbstractParseFunction, BaseModel):
    """
    Parses a thought/discussion followed by a single command block wrapped in triple backticks:
    DISCUSSION
    Reasoning about the next step...
    ```
    open src/main.py
    ```
    """

    error_message: str = textwrap.dedent("""\
    Your output was not formatted correctly. Always include ONE discussion/reasoning section and ONE command inside triple backticks:
    DISCUSSION
    Explain your analysis and what command you will run next.

    ```
    <single_command_here>
    ```
    """)
    type: Literal["thought_action"] = "thought_action"

    def __call__(self, model_response: dict[str, Any], commands: list[Command], strict: bool = False) -> tuple[str, str]:
        message = normalize_malformed_fences((model_response.get("message") or "").strip())
        # Strip <think>...</think> blocks if present from Qwen3/DeepSeek reasoning models
        think_match = re.search(r"<think>(.*?)</think>", message, re.DOTALL)
        extracted_think = ""
        if think_match:
            extracted_think = think_match.group(1).strip()
            message_clean = (message[: think_match.start()] + message[think_match.end() :]).strip()
        else:
            message_clean = message

        # Only treat a triple-backtick run at the START of a line (or right at the
        # very end of the message) as the closing fence. Inline ``` inside a code
        # payload (e.g. an f-string like `f"```\n{body}\n```"`) must not truncate
        # the action, otherwise write_file content gets cut off mid-string.
        pattern = re.compile(
            r"```(\w+)?[^\n]*\n(.*?)(?:\n```[ \t]*(?=\n|\Z)|```[ \t]*\Z|\Z)",
            re.DOTALL,
        )
        matches = list(pattern.finditer(message_clean))
        if not matches:
            # Recover a command from leaked <tool_call>/<shell>/<arg_key> XML instead of
            # letting it fall through to a plain `submit` answer.
            leaked_action = _extract_leaked_toolcall(message_clean)
            if leaked_action:
                leaked_thought = re.sub(r"<[^>]+>", " ", message_clean).strip()[:300]
                return (leaked_thought, leaked_action)
            # Check single-line backtick block ```cmd```
            inline = re.search(r"```([^`\n]+)```", message_clean)
            if inline:
                action = inline.group(1).strip()
                thought = message_clean[: inline.start()].strip()
                return (f"{extracted_think}\n{thought}".strip() if extracted_think else thought), action
            # Fallback for unclosed triple-backtick code block (e.g., extreme truncated output)
            unclosed = re.search(r"```(\w+)?\s*\n(.*)$", message_clean, re.DOTALL)
            if unclosed:
                action = unclosed.group(2).strip()
                if action:
                    thought = message_clean[: unclosed.start()].strip()
                    return (f"{extracted_think}\n{thought}".strip() if extracted_think else thought), action
            # Fallback if the model emitted a standalone write_file/edit command without fences
            bare_write = re.search(
                r"(?m)^(write_file|create_file|save_file)\s+(?:\"[^\n\"]+\"|\S+)[ \t]*\n.*$",
                message_clean,
                re.DOTALL,
            )
            if bare_write:
                action = bare_write.group(0).strip()
                thought = message_clean[: bare_write.start()].strip()
                return (f"{extracted_think}\n{thought}".strip() if extracted_think else thought), action
            bare_edit = re.search(
                r"(?m)^edit\s+(?:(?:\"[^\n\"]+\"|\S+)\s+)?\d+:\d+[ \t]*\n.*$",
                message_clean,
                re.DOTALL,
            )
            if bare_edit:
                action = bare_edit.group(0).strip()
                thought = message_clean[: bare_edit.start()].strip()
                return (f"{extracted_think}\n{thought}".strip() if extracted_think else thought), action
            # Guard: NEVER silently turn an action-promise prose reply ("Исправляю инициализацию...")
            # into `submit`! Force a requery so the model emits a real code/edit command.
            looks_like_action_promise = bool(
                re.search(
                    r"(?is)^(?:[^\wА-Яа-я]*)"
                    r"(?:исправля|поправл|перезаписыва|переписыва|перепиш|отредактиру|добавля|добавлю|"
                    r"создаю|создам|сделаю\s+верси|обновля|сейчас\s+(?:исправ|перепиш|создам|добав|провер)|"
                    r"давайте\s+(?:исправ|перепиш|создам|добав)|"
                    r"я\s+(?:исправ|перепиш|создам|добав|отредактир)|"
                    r"fix(?:ing)?\s+(?:the|this)|i(?:'ll| will)\s+(?:fix|edit|update|rewrite|create))",
                    message_clean.strip(),
                )
            )
            if looks_like_action_promise:
                raise FormatError(
                    "Вы написали намерение исправить/создать код словами, НО не вывели блок команды! "
                    "Обязательно выведите команду внутри ``` ... ```:\n"
                    "```\nwrite_file \"имя_файла.py\"\n<код>\nend_of_file\n```\n"
                    "или\n```\nedit <начало>:<конец>\n<код>\nend_of_edit\n```"
                )
            # If the model gave a direct conversational response without needing a command, submit it cleanly
            if message_clean and not strict:
                thought = extracted_think or "Direct response from model"
                safe_reply = message_clean.strip()
                return thought, f"submit {safe_reply}"
            raise FormatError(self.format_error_template)

        known_cmd_names = {c.name for c in commands} | {
            "write_file", "create_file", "save_file", "open", "edit", "insert", "create",
            "goto", "scroll_down", "scroll_up", "find_file", "search_dir", "search_file",
            "filemap", "sandbox_test", "test_file", "verify", "str_replace_editor", "vuln_scan", "flag_scan", "binary_inspect",
            "hex_view", "crypto_codec", "http_probe", "port_scan", "session_open",
            "session_send", "session_read", "session_close", "view_image", "attach_file",
            "list_attachments", "submit", "exit_forfeit", "forfeit", "cd", "dir", "ls",
            "python", "pytest", "git", "pip", "cat", "type", "echo", "mkdir",
            "apply_patch", "run_tests", "harness_verify", "harness_rollback", "harness_trace",
            "inherit_apply", "inherit_subclass", "inherit_repair", "inherit_history", "inherit_rollback",
            "mem_search", "mem_decision", "mem_graph", "mem_compress",
            "web_search", "web_read", "gh_issue", "gh_search", "reach_doctor",
            "delegate", "orchestrate", "list_roles", "project_scan", "project_setup",
            "router_status", "router_refresh", "router_strategy",
            "repo_clone", "repo_status", "repo_files", "repo_pull", "repo_install",
            "repo_test", "repo_context", "repo_open", "editor_open",
        }

        def _is_discussion_gap(blk: str) -> bool:
            s = blk.lstrip()
            return bool(re.match(r"^(?:DISCUSSION|THOUGHT|\[?DISCUSSION\]?)\b", s, re.IGNORECASE))

        # If fences are odd and the trailing unclosed fence holds a valid command, prefer it over broken earlier pairs.
        if message_clean.count("```") % 2 == 1:
            last_open_idx = message_clean.rfind("```")
            trailing_m = re.match(r"```(\w+)?\s*\n(.*)$", message_clean[last_open_idx:], re.DOTALL)
            if trailing_m:
                t_body = trailing_m.group(2).strip()
                t_first = t_body.split()[0] if t_body.split() else ""
                if t_first in known_cmd_names and not _is_discussion_gap(t_body):
                    thought = re.sub(
                        r"^DISCUSSION\s*:?\s*", "", message_clean[:last_open_idx].strip(), flags=re.IGNORECASE
                    ).strip()
                    if extracted_think:
                        thought = f"[Мысли модели]: {extracted_think}\n\n{thought}".strip()
                    return thought, t_body

        # Prefer the last valid command block (never select prose/DISCUSSION accidentally trapped between mismatched fences)
        cmd_matches = [
            m
            for m in matches
            if m.group(2).strip()
            and m.group(2).strip().split()[0] in known_cmd_names
            and not _is_discussion_gap(m.group(2))
        ]
        if cmd_matches:
            non_submit = [
                m for m in cmd_matches if m.group(2).strip().split()[0] not in ("submit", "exit_forfeit", "forfeit")
            ]
            last_match = non_submit[-1] if non_submit else cmd_matches[-1]
        else:
            non_gap_matches = [m for m in matches if m.group(2).strip() and not _is_discussion_gap(m.group(2))]
            if non_gap_matches:
                last_match = non_gap_matches[-1]
            else:
                bare_write_after = re.search(
                    r"(?m)^(write_file|create_file|save_file)\s+(?:\"[^\n\"]+\"|\S+)[ \t]*\n.*$",
                    message_clean,
                    re.DOTALL,
                )
                if bare_write_after:
                    action = bare_write_after.group(0).strip()
                    thought = re.sub(
                        r"^DISCUSSION\s*:?\s*", "", message_clean[: bare_write_after.start()].strip(), flags=re.IGNORECASE
                    ).strip()
                    if extracted_think:
                        thought = f"[Мысли модели]: {extracted_think}\n\n{thought}".strip()
                    return thought, action
                last_match = matches[-1]

        lang_tag = (last_match.group(1) or "").strip().lower()
        action = last_match.group(2).strip()

        # Do not execute illustrative shell/run example blocks (e.g. `**Запуск:**\n```bash\npython3 ...```)
        # when the model has no actual file/edit/test ACI command and is just summarizing how to run it.
        first_cmd_word = action.split()[0] if action.split() else ""
        preceding_tail = message_clean[: last_match.start()].rstrip()[-160:]
        has_real_aci_cmd = any(
            (m.group(2).strip().split()[0] if m.group(2).strip() else "")
            in (
                "write_file",
                "create_file",
                "save_file",
                "edit",
                "open",
                "sandbox_test",
                "test_file",
                "verify",
                "insert",
                "create",
                "str_replace_editor",
            )
            for m in matches
        )
        if (
            not strict
            and not has_real_aci_cmd
            and (lang_tag in ("bash", "sh", "zsh", "shell", "powershell", "cmd") or first_cmd_word in ("python", "python3"))
            and re.search(
                r"(?is)(?:запуск(?:\s+(?:игры|программы|скрипта|файла))?|для\s+запуска|как\s+запустить|запустите|чтобы\s+запустить|инструкция(?:\s+по\s+запуску)?|usage|how\s+to\s+run|run\s+with)\s*(?:\*\*|__|\*)?\s*:?\s*(?:\*\*|__|\*)?\s*$",
                preceding_tail,
            )
        ):
            thought = extracted_think or "Direct response from model"
            safe_reply = message_clean.strip()
            return thought, f"submit {safe_reply}"

        # Guard against mismatched earlier unclosed fence swallowing `DISCUSSION` into `action`
        # while the complete trailing command sits right after `last_match.end()`.
        tail_after_match = message_clean[last_match.end() :].strip()
        if (
            re.match(r"^(write_file|create_file|save_file|edit)\b", action)
            and not re.search(r"(?m)^(end_of_file|end_of_edit|EOF)\s*$", action)
            and re.search(r"(?m)^DISCUSSION\b", action)
        ):
            trailing_cmd = re.search(
                r"(?m)^(write_file|create_file|save_file|edit)\s+(?:\"[^\n\"]+\"|\S+|[0-9]+:[0-9]+)[ \t]*\n.*$",
                tail_after_match,
                re.DOTALL,
            )
            if trailing_cmd:
                action = trailing_cmd.group(0).strip()
            else:
                action = re.split(r"(?m)^DISCUSSION\b", action, maxsplit=1)[0].strip()

        thought = (message_clean[: last_match.start()] + message_clean[last_match.end() :]).strip()
        thought = re.sub(r"^DISCUSSION\s*:?\s*", "", thought, flags=re.IGNORECASE).strip()
        if extracted_think:
            thought = f"[Мысли модели]: {extracted_think}\n\n{thought}".strip()
        if not action:
            raise FormatError("Empty command block inside triple backticks.")

        # Smart Harness Adaptation:
        # If the model output a raw Python/HTML/JS/C code block instead of an ACI command,
        # automatically convert it into `write_file <filename>\n<code>\nend_of_file`!
        first_word = action.split()[0] if action.split() else ""
        looks_like_raw_code = (
            lang_tag in ("python", "py", "html", "js", "javascript", "css", "c", "cpp", "json")
            or first_word in ("import", "from", "def", "class", "<!DOCTYPE", "<html", "#include", "#!")
        ) and first_word not in known_cmd_names

        if looks_like_raw_code:
            # Try to find a full path (Windows or Linux) or filename in thought or first comment line
            abs_match = re.search(
                r"((?:[A-Za-z]:[\\/]|/(?:home|mnt|tmp|opt|var|srv)/)[^\s\"'<>]+\.(?:py|html|js|css|c|cpp|json|txt|bat|sh))",
                f"{action[:200]} {thought}",
            )
            fname_match = re.search(r"\b([A-Za-z0-9_\-]+\.(?:py|html|js|css|c|cpp|json|txt|bat|sh))\b", f"{action[:200]} {thought}")
            ext_map = {"python": ".py", "py": ".py", "html": ".html", "js": ".js", "css": ".css", "c": ".c", "cpp": ".cpp", "json": ".json"}
            default_name = f"generated_code{ext_map.get(lang_tag, '.py')}"
            target_fname = abs_match.group(1) if abs_match else (fname_match.group(1) if fname_match else default_name)
            action = f'write_file "{target_fname}"\n{action}\nend_of_file'

        return thought, action


class XMLThoughtActionParser(AbstractParseFunction, BaseModel):
    error_message: str = textwrap.dedent("""\
    Please format your response with <thought> and <command> XML tags:
    <thought>
    Your reasoning here.
    </thought>
    <command>
    your_command_here
    </command>
    """)
    type: Literal["thought_action_xml"] = "thought_action_xml"

    def __call__(self, model_response: dict[str, Any], commands: list[Command], strict: bool = False) -> tuple[str, str]:
        message = model_response.get("message") or ""
        cmd_match = re.search(r"<command>(.*?)</command>", message, re.DOTALL | re.IGNORECASE)
        if not cmd_match:
            raise FormatError(self.format_error_template)
        action = cmd_match.group(1).strip()
        thought_match = re.search(r"<thought>(.*?)</thought>", message, re.DOTALL | re.IGNORECASE)
        thought = thought_match.group(1).strip() if thought_match else message[: cmd_match.start()].strip()
        return thought, action


class JsonParser(AbstractParseFunction, BaseModel):
    error_message: str = 'Respond with valid JSON: {"thought": "...", "command": {"name": "...", "arguments": {...}}}'
    type: Literal["json"] = "json"

    def __call__(self, model_response: dict[str, Any], commands: list[Command], strict: bool = False) -> tuple[str, str]:
        message = (model_response.get("message") or "").strip()
        # Extract JSON block if wrapped in markdown
        code_match = re.search(r"```(?:json)?\s*\n(.*?)```", message, re.DOTALL)
        raw_json = code_match.group(1).strip() if code_match else message
        try:
            data = json.loads(raw_json)
        except Exception as exc:
            raise FormatError(self.format_error_template) from exc

        thought = data.get("thought", "")
        cmd_obj = data.get("command") or data.get("action")
        if isinstance(cmd_obj, str):
            return thought, cmd_obj
        if isinstance(cmd_obj, dict):
            name = cmd_obj.get("name", "")
            args = cmd_obj.get("arguments", {})
            if name == "bash" and "command" in args:
                return thought, str(args["command"])
            parts = [name]
            for k, v in args.items():
                parts.append(shlex.quote(str(v)) if " " in str(v) else str(v))
            return thought, " ".join(parts)
        raise FormatError(self.format_error_template)


class FunctionCallingParser(AbstractParseFunction, BaseModel):
    """
    Parses OpenAI-style `tool_calls`.
    Also includes an automatic fallback to `ThoughtActionParser` so local Google Colab
    models (e.g. Qwen2.5-Coder, DeepSeek, Llama-3, Mistral) work seamlessly whether they
    emit structured `tool_calls` OR markdown ```command``` blocks!
    """

    error_message: str = textwrap.dedent("""\
    {%- if error_code == "missing" -%}
    Your last output did not use any tool call or command block! Please either invoke a tool/function call or provide a command in a ``` code block.
    {%- elif error_code == "multiple" -%}
    Please issue only a SINGLE tool call or command per step.
    {%- else -%}
    Tool call error: {{exception_message}}
    {%- endif -%}
    """)
    type: Literal["function_calling"] = "function_calling"
    allow_markdown_fallback: bool = True

    def _parse_tool_call(self, call: dict[str, Any], commands: list[Command]) -> str:
        fn = call.get("function", {})
        name = fn.get("name", "")
        raw_args = fn.get("arguments", "{}")
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except Exception as exc:
                raise FunctionCallingFormatError(f"Invalid JSON arguments: {exc}", error_code="invalid_json") from exc
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}

        if name == "bash":
            return str(args.get("command", ""))

        cmd_map = {c.name: c for c in commands}
        cmd_def = cmd_map.get(name)
        if not cmd_def:
            # Generic formatting
            parts = [name]
            for val in args.values():
                s = str(val)
                parts.append(f'"{s}"' if (" " in s or "\n" in s) else s)
            return " ".join(parts)

        if cmd_def.end_name and len(cmd_def.arguments) >= 1:
            # Multiline command with end marker
            parts = [name]
            body = ""
            for i, arg_def in enumerate(cmd_def.arguments):
                val = args.get(arg_def.name)
                if val is None:
                    continue
                if i == len(cmd_def.arguments) - 1 and "\n" in str(val):
                    body = str(val)
                else:
                    s = str(val)
                    parts.append(f'"{s}"' if " " in s else s)
            if body:
                return f"{' '.join(parts)}\n{body}\n{cmd_def.end_name}"

        parts = [name]
        for arg_def in cmd_def.arguments:
            if arg_def.name in args and args[arg_def.name] is not None:
                val_str = str(args[arg_def.name])
                if " " in val_str or "\n" in val_str:
                    # Escape quotes safely
                    escaped = val_str.replace("\\", "\\\\").replace('"', '\\"')
                    parts.append(f'"{escaped}"')
                else:
                    parts.append(val_str)
            elif arg_def.required:
                raise FunctionCallingFormatError(
                    f"Missing required argument '{arg_def.name}' for tool '{name}'",
                    error_code="missing_arg",
                )
        return " ".join(parts)

    def __call__(self, model_response: dict[str, Any], commands: list[Command], strict: bool = False) -> tuple[str, str]:
        tool_calls = model_response.get("tool_calls")
        message = (model_response.get("message") or "").strip()

        if tool_calls:
            if len(tool_calls) > 1 and strict:
                raise FunctionCallingFormatError("Multiple tool calls not allowed", error_code="multiple")
            action = self._parse_tool_call(tool_calls[0], commands)
            return message, action

        if self.allow_markdown_fallback and message:
            try:
                return ThoughtActionParser()(model_response, commands, strict=strict)
            except FormatError:
                pass

        raise FunctionCallingFormatError("No tool calls or command blocks found in response.", error_code="missing")


ParseFunction = Annotated[
    ActionParser
    | ActionOnlyParser
    | ThoughtActionParser
    | XMLThoughtActionParser
    | JsonParser
    | FunctionCallingParser,
    Field(discriminator="type"),
]
