"""Single-instance task runner for VortexCode (CLI & programmatic)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
import yaml
from rich import box
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.syntax import Syntax

from vortexcode import CONFIG_DIR
from vortexcode.agent.agents import DefaultAgent, DefaultAgentConfig
from vortexcode.agent.hooks.abstract import AbstractAgentHook
from vortexcode.agent.problem_statement import (
    CyberTargetStatement,
    MultimodalAttachmentStatement,
    TextProblemStatement,
)
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
from vortexcode.formatting import clean_model_text, format_math_text
from vortexcode.security import redact_secrets
from vortexcode.types import AgentInfo, AgentRunResult, StepOutput, Trajectory

console = Console(legacy_windows=False)

_CODE_EDIT_CMDS = ("write_file", "create_file", "save_file", "create", "edit", "insert", "str_replace_editor")

_LAST_COLLAPSED_CODE: dict[str, Any] = {
    "code": "",
    "title": "",
    "file_path": "",
    "lines": 0,
    "chars": 0,
}


def register_collapsible_code(
    code: str,
    title: str = "",
    file_path: str | Path | None = None,
) -> dict[str, Any]:
    """Store the latest large code block so the user can expand it anytime via Alt+E or /expand."""
    norm = (code or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    lines_cnt = len(norm.splitlines()) if norm else 0
    _LAST_COLLAPSED_CODE.update(
        {
            "code": norm,
            "title": title or (Path(file_path).name if file_path else "Код"),
            "file_path": str(file_path) if file_path else "",
            "lines": lines_cnt,
            "chars": len(norm),
        }
    )
    return dict(_LAST_COLLAPSED_CODE)


def get_last_collapsed_code() -> dict[str, Any]:
    """Return a shallow copy of the currently registered collapsible code entry."""
    return dict(_LAST_COLLAPSED_CODE)


def format_collapsed_code_snippet(
    code: str,
    head_lines: int = 4,
    tail_lines: int = 3,
) -> str:
    """
    Format code as a compact collapsible preview with line numbers.
    Codes with `> head_lines + tail_lines + 2` lines fold the middle behind an expand banner.
    """
    norm = (code or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    if not norm:
        return "(пустой файл)"
    lines = norm.splitlines()
    total = len(lines)
    width = max(2, len(str(total)))
    if total <= head_lines + tail_lines + 2:
        return "\n".join(f"{idx:>{width}} | {ln}" for idx, ln in enumerate(lines, 1))

    hidden = total - head_lines - tail_lines
    out = [f"{idx:>{width}} | {lines[idx - 1]}" for idx in range(1, head_lines + 1)]
    out.append(
        f"   ⋮  [ 🔽 Скрыто {hidden} строк кода — нажмите Alt+E (или введите /expand) чтобы рассмотреть полностью ]  ⋮"
    )
    start_tail = total - tail_lines + 1
    for idx in range(start_tail, total + 1):
        out.append(f"{idx:>{width}} | {lines[idx - 1]}")
    return "\n".join(out)


def _format_collapsed_markup(code: str, head_lines: int = 4, tail_lines: int = 3) -> str:
    """Format collapsed code snippet safely with Rich styling for Panel output."""
    snippet = format_collapsed_code_snippet(code, head_lines=head_lines, tail_lines=tail_lines)
    styled_lines: list[str] = []
    for ln in snippet.splitlines():
        if "Скрыто " in ln and "Alt+E" in ln:
            styled_lines.append(f"[bold bright_yellow]{rich_escape(ln)}[/bold bright_yellow]")
        else:
            styled_lines.append(f"[dim cyan]{rich_escape(ln)}[/dim cyan]")
    return "\n".join(styled_lines)


def render_collapsed_code_panel(
    code: str,
    title: str = "",
    file_path: str | Path | None = None,
    head_lines: int = 4,
    tail_lines: int = 3,
) -> Panel:
    """Build a compact Rich Panel preview for large code with Alt+E /expand hint."""
    info = register_collapsible_code(code, title=title, file_path=file_path)
    lines_cnt = info["lines"]
    chars_cnt = info["chars"]
    hdr_name = info["title"] or "Код"
    body_parts: list[str] = []
    if info["file_path"]:
        body_parts.append(f"[bold cyan]📂 Файл:[/bold cyan] {rich_escape(info['file_path'])}")
    body_parts.append(_format_collapsed_markup(info["code"], head_lines=head_lines, tail_lines=tail_lines))
    body_parts.append(
        f"[bold green]💡 Нажмите [bright_yellow]Alt+E[/bright_yellow] (или [bright_yellow]F2[/bright_yellow]) "
        f"или введите [bright_yellow]/expand[/bright_yellow] чтобы раскрыть все {lines_cnt} строк полностью[/bold green]"
    )
    return Panel(
        "\n".join(body_parts),
        title=f"[bold bright_cyan]📦 Свернутый код: {rich_escape(hdr_name)} ({lines_cnt} стр., {chars_cnt} симв.)[/bold bright_cyan]",
        box=box.ROUNDED,
        border_style="bright_blue",
        padding=(0, 1),
    )


def _guess_syntax_lexer(file_path: str, code: str) -> str:
    if file_path:
        try:
            lexer = Syntax.guess_path(file_path)
            if lexer and lexer != "default":
                return lexer
        except Exception:
            pass
        ext = Path(file_path).suffix.lower()
        ext_map = {
            ".py": "python",
            ".js": "javascript",
            ".ts": "typescript",
            ".tsx": "tsx",
            ".jsx": "jsx",
            ".json": "json",
            ".yaml": "yaml",
            ".yml": "yaml",
            ".html": "html",
            ".css": "css",
            ".sh": "bash",
            ".ps1": "powershell",
            ".bat": "batch",
            ".c": "c",
            ".cpp": "cpp",
            ".h": "c",
            ".sql": "sql",
            ".md": "markdown",
        }
        if ext in ext_map:
            return ext_map[ext]
    if any(kw in code for kw in ("def ", "import ", "class ", "from ")):
        return "python"
    return "python"


def print_expanded_code(
    console_obj: Console | None = None,
    fallback_path: str | Path | None = None,
) -> bool:
    """Print the full syntax-highlighted code from `_LAST_COLLAPSED_CODE` (or `fallback_path`)."""
    target_console = console_obj or console
    entry = dict(_LAST_COLLAPSED_CODE)
    code = str(entry.get("code") or "")
    file_path = str(entry.get("file_path") or "")
    title = str(entry.get("title") or "")

    if not code and fallback_path:
        try:
            p = Path(fallback_path)
            if p.exists() and p.is_file():
                code = p.read_text(encoding="utf-8", errors="replace").rstrip("\n")
                file_path = str(p.resolve())
                title = p.name
                register_collapsible_code(code, title=title, file_path=file_path)
        except Exception:
            pass

    if not code:
        target_console.print("[yellow]ℹ️ Нет сохраненного/свернутого кода для раскрытия.[/yellow]")
        return False

    lines_cnt = len(code.splitlines())
    lexer = _guess_syntax_lexer(file_path, code)
    syntax = Syntax(code, lexer, theme="monokai", line_numbers=True, word_wrap=True)
    header_lbl = rich_escape(file_path or title or "Код")
    target_console.print(
        Panel(
            syntax,
            title=f"[bold bright_green]📖 Полный код: {header_lbl} ({lines_cnt} строк)[/bold bright_green]",
            subtitle="[dim]Используйте /paste или задавайте следующую задачу для правок[/dim]",
            box=box.ROUNDED,
            border_style="bright_cyan",
            padding=(0, 1),
        )
    )
    return True


def _extract_code_from_action_or_file(step: StepOutput, open_f: str) -> str:
    """Extract updated source code from `open_f` on disk or from the `step.action` payload."""
    if open_f and open_f != "n/a":
        try:
            p = Path(open_f)
            if p.exists() and p.is_file() and p.stat().st_size <= 250_000:
                return p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
    act_lines = (step.action or "").splitlines()
    if len(act_lines) > 1:
        body = act_lines[1:]
        while body and body[-1].strip() in ("```", "end_of_file", "end_of_edit", "end_of_insert", "EOF"):
            body.pop()
        return "\n".join(body)
    return ""


def _summarize_cli_action(thought: str, action: str) -> tuple[str, bool]:
    """Build a concise 1-line CLI summary for file actions without dumping raw source code."""
    raw = (action or "").strip()
    lines = raw.splitlines()
    first = lines[0].strip() if lines else ""
    parts = first.split()
    cmd = parts[0].lower() if parts else ""
    note = " ".join(clean_model_text(thought or "").split()).strip()

    if cmd in _CODE_EDIT_CMDS:
        body_lines = max(0, len(lines) - 2) if lines and lines[-1].strip() in ("end_of_file", "end_of_edit", "EOF") else max(0, len(lines) - 1)
        if cmd in ("write_file", "create_file", "save_file", "create"):
            target = first[len(parts[0]) :].strip().strip("\"'<>")
            desc = f"Создаю/перезаписываю `{target or 'файл'}` ({body_lines} строк)"
        elif cmd == "edit":
            rng = parts[-1] if len(parts) > 1 else ""
            desc = f"Редактирую строки {rng or '...'} ({body_lines} строк)"
        elif cmd == "insert":
            ln = parts[1] if len(parts) > 1 else "?"
            desc = f"Вставляю код после строки {ln} ({body_lines} строк)"
        else:
            desc = f"{first[:80]} ({body_lines} строк)"
        if note and note != "(no discussion)":
            return f"{desc} — [dim]{note[:120]}[/dim]", True
        return desc, True

    if cmd == "submit":
        summary = raw[len(parts[0]) :].strip()
        return f"Завершаю задачу: {summary[:200]}", True

    compact = raw if len(lines) <= 4 and len(raw) <= 220 else (f"{first[:160]} ... ({len(lines)} строк)")
    if note:
        return f"{compact} [dim]({note[:100]})[/dim]", False
    return compact, False


def _format_cli_observation(step: StepOutput) -> tuple[str, str]:
    """Format step observation concisely: show file path + what was done instead of source dumps."""
    obs = (step.observation or "").strip()
    open_f = str(step.state.get("open_file", "n/a"))
    first_act = (step.action or "").splitlines()[0].strip() if step.action else ""
    cmd = first_act.split()[0].lower() if first_act.split() else ""
    thought = " ".join(clean_model_text(step.thought or "").split()).strip()

    # Syntax / linter error: show concise diagnostics ONLY (strip 100-line file window dump)
    if (
        "was NOT applied" in obs
        or "Syntax check warning" in obs
        or "rejected due to syntax error" in obs
    ):
        head = obs.split("[File:", 1)[0].strip()
        return head[:900], "bold red"

    # Successful file creation / modification: show path & short explanation + collapsible code preview
    if cmd in _CODE_EDIT_CMDS and (
        "File updated successfully" in obs
        or "✅ Файл `" in obs
        or "No changes applied:" in obs
        or "Insert applied." in obs
        or "Created file `" in obs
        or "Successfully replaced" in obs
        or "Successfully wrote" in obs
    ):
        lines_out = [
            f"[bold green]✅ Сохранено:[/bold green] {rich_escape(open_f or '(файл)')}",
        ]
        if thought and thought != "(no discussion)" and "```" not in thought:
            lines_out.append(f"[bold white]📝 {rich_escape(thought[:220])}[/bold white]")
        code_body = _extract_code_from_action_or_file(step, open_f)
        if code_body.strip():
            info = register_collapsible_code(
                code_body,
                title=Path(open_f).name if open_f and open_f != "n/a" else "Код",
                file_path=open_f if open_f and open_f != "n/a" else "",
            )
            if info["lines"] > 9:
                lines_out.append(_format_collapsed_markup(code_body, head_lines=4, tail_lines=3))
            lines_out.append(
                f"[dim yellow]💡 Alt+E или /expand — показать все {info['lines']} строк[/dim yellow]"
            )
        return "\n".join(lines_out), "green"

    if "ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ" in obs or "❌ ОБНАРУЖЕН" in obs:
        head = obs.split("[File:", 1)[0].strip()
        return rich_escape(head[:900]), "bold yellow"

    if "[File:" in obs:
        header = obs.split("\n", 1)[0]
        return (
            f"{rich_escape(header)}\n"
            f"[dim]📄 Файл открыт в контексте: {rich_escape(open_f)} (код скрыт для чистоты терминала — Alt+E или /expand показать полностью)[/dim]",
            "magenta",
        )

    if len(obs) > 800:
        clipped_lines = rich_escape("\n".join(obs.splitlines()[:14]))
        return clipped_lines + f"\n[dim]... (сокращено, всего {len(obs)} симв.)[/dim]", "magenta"

    return rich_escape(obs) if obs else "(выполнено)", "magenta"


class RichConsoleAgentHook(AbstractAgentHook):
    def __init__(self) -> None:
        self.step_num = 0
        self._status_spinner: Any = None
        self._edited_paths: list[str] = []
        self._notes: list[str] = []

    def _stop_spinner(self) -> None:
        if self._status_spinner is not None:
            try:
                self._status_spinner.stop()
            except Exception:
                pass
            self._status_spinner = None

    def on_run_start(self) -> None:
        self._edited_paths.clear()
        self._notes.clear()

    def on_step_start(self) -> None:
        self.step_num += 1

    def on_actions_generated(self, *, step: StepOutput) -> None:
        if step.action.startswith("submit "):
            return
        summary, is_compact = _summarize_cli_action(step.thought, step.action)
        if is_compact:
            console.print(f"[dim cyan]  ▸ Шаг #{self.step_num}:[/dim cyan] {summary}")
        else:
            console.print(
                Panel(
                    summary,
                    title=f"[bold green]Шаг #{self.step_num}[/bold green]",
                    box=box.ROUNDED,
                    border_style="cyan",
                    padding=(0, 1),
                )
            )

    def on_action_started(self, *, step: StepOutput) -> None:
        if step.action.startswith("submit "):
            return
        if getattr(console, "is_terminal", False):
            cmd = (step.action or "").split()[0].lower() if (step.action or "").split() else ""
            label = "Применяю изменения в файле..." if cmd in _CODE_EDIT_CMDS else "Выполняю команду..."
            try:
                self._status_spinner = console.status(f"[cyan]{label}[/cyan]", spinner="dots")
                self._status_spinner.start()
            except Exception:
                self._status_spinner = None

    def on_action_executed(self, *, step: StepOutput) -> None:
        self._stop_spinner()

    def on_step_done(self, *, step: StepOutput, info: AgentInfo) -> None:
        self._stop_spinner()
        if step.action.startswith("submit "):
            return
        open_f = str(step.state.get("open_file", "") or "")
        if open_f and open_f != "n/a" and step.exit_status in ("file_created", "edited", None):
            if open_f not in self._edited_paths and any(
                k in (step.observation or "") for k in ("✅ Файл `", "File updated successfully", "Insert applied.", "Created file `", "Successfully replaced", "Successfully wrote")
            ):
                self._edited_paths.append(open_f)
        note = " ".join(clean_model_text(step.thought or "").split()).strip()
        if note and note != "(no discussion)" and note not in self._notes:
            self._notes.append(note)

        body, border = _format_cli_observation(step)
        action_first = (step.action or "").splitlines()[0].strip() if step.action else ""
        action_target = ""
        if action_first:
            quoted = re.search(r'"([^"]+)"', action_first)
            if quoted:
                action_target = quoted.group(1)
            else:
                parts = action_first.split()
                if len(parts) >= 2 and parts[0].lower() in (
                    "write_file",
                    "create_file",
                    "save_file",
                    "edit",
                    "insert",
                    "make_docx",
                    "write_docx",
                    "open",
                ):
                    action_target = parts[1].strip("\"'")
        target_source = action_target or open_f
        target = (
            Path(target_source).name
            if target_source and target_source != "n/a"
            else "workspace"
        )
        console.print(
            Panel(
                body,
                title=f"[bold {border}]⚡ {step.execution_time}s · {rich_escape(target)}[/bold {border}]",
                subtitle="[dim]Alt+E / /expand — детали[/dim]",
                box=box.ROUNDED,
                border_style=border,
                padding=(0, 1),
            )
        )

    def on_run_done(self, *, trajectory: Trajectory, info: AgentInfo) -> None:
        self._stop_spinner()
        exit_st = info.get("exit_status")
        sub = clean_model_text(str(info.get("submission") or "")).strip()
        sub = redact_secrets(format_math_text(sub))
        if self._edited_paths:
            if exit_st == "file_created" or not sub or sub.startswith("Файл:"):
                return
            console.print(
                Panel(
                    Markdown(sub),
                    title="[bold bright_green]🤖 Ответ[/bold bright_green]",
                    box=box.ROUNDED,
                    border_style="bright_green",
                    padding=(0, 1),
                )
            )
            return
        if exit_st == "submitted" and sub:
            console.print(
                Panel(
                    Markdown(sub),
                    title="[bold bright_cyan]🤖 VortexCode[/bold bright_cyan]",
                    box=box.ROUNDED,
                    border_style="cyan",
                    padding=(0, 1),
                )
            )


def run_single_task(
    prompt: str,
    *,
    mode: str = "hybrid",
    workspace_dir: Path = Path("."),
    attachments: list[str] | None = None,
    colab_url: str | None = None,
    model_name: str | None = None,
    max_steps: int = 20,
    role: str | None = None,
    pipeline: str | None = None,
) -> AgentRunResult:
    config_map = {
        "coder": CONFIG_DIR / "coder.yaml",
        "swe": CONFIG_DIR / "coder.yaml",
        "hybrid": CONFIG_DIR / "default.yaml",
        "cybersec": CONFIG_DIR / "cybersec_enigma.yaml",
        "audit": CONFIG_DIR / "vuln_audit.yaml",
    }
    cfg_path = config_map.get(mode, CONFIG_DIR / "default.yaml")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    agent_cfg = DefaultAgentConfig.model_validate(raw.get("agent", raw))
    from vortexcode.agent.mode_prompts import apply_mode_overrides

    apply_mode_overrides(agent_cfg, mode)
    agent_cfg.max_steps = max_steps

    if colab_url and hasattr(agent_cfg.model, "colab_url"):
        agent_cfg.model.colab_url = colab_url
    if model_name and hasattr(agent_cfg.model, "name"):
        agent_cfg.model.name = model_name
    if not colab_url and not model_name:
        try:
            from vortexcode.model_center.integration import apply_registry_override

            agent_cfg = apply_registry_override(agent_cfg)
        except Exception:
            pass

    env = VortexEnv(EnvironmentConfig(workspace_dir=workspace_dir, plugins=agent_cfg.plugins))
    env.start()

    for att in attachments or []:
        try:
            if att.startswith(("http://", "https://")):
                env.attachments.attach_url(att)
            else:
                env.attachments.attach_path(att)
        except Exception as exc:
            console.print(f"[yellow]⚠️ Attachment warning ({att}): {exc}[/yellow]")

    try:
        if pipeline:
            pipe_res = env.orchestrator.run_pipeline(pipeline, prompt, env, agent_cfg=agent_cfg)
            summary = "\n\n".join(
                f"### [{st['role']}] ({st['status']})\n{st['summary']}"
                for st in pipe_res.get("stages", [])
            )
            console.print(Panel(Markdown(summary or "Pipeline completed."), title=f"🧩 Pipeline: {pipeline}", border_style="cyan"))
            return AgentRunResult(
                info={
                    "exit_status": "submitted" if pipe_res.get("passed") else "pipeline_issues",
                    "submission": summary,
                    "mode": mode,
                },
                trajectory=[],
                history=[],
            )

        if role and role.strip().lower() not in ("", "coordinator"):
            from vortexcode.agent.orchestrator import BUILTIN_ROLES

            spec = BUILTIN_ROLES.get(role.strip().lower())
            if spec:
                agent_cfg.role = spec.name
                agent_cfg.allowed_tools = list(spec.allowed_tools)
                agent_cfg.templates.system_template = spec.system_prompt

        if mode == "cybersec":
            ps = CyberTargetStatement(text=prompt, category="ctf")
        elif env.attachments.records:
            ps = MultimodalAttachmentStatement(text=prompt)
        else:
            ps = TextProblemStatement(text=prompt)

        agent = DefaultAgent.from_config(agent_cfg)
        agent.add_hook(RichConsoleAgentHook())
        return agent.run(
            env=env,
            problem_statement=ps,
            output_dir=workspace_dir / "trajectories",
        )
    finally:
        env.close()
