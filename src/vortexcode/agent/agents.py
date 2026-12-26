"""
Core Agent Harness for VortexCode (DefaultAgent, ShellAgent, CyberAgent).

Implements the full SWE-agent + EnIGMA execution loop:
- Jinja2 TemplateConfig (system_template, instance_template, next_step_template, truncation, review_on_submit)
- History processing pipeline (LastNObservations, ImageParsing, EnigmaSummarizer)
- Multimodal & File Attachment injection into prompt context
- Requery loop on FormatError or BlockedActionError
- Interactive Human Step-In (^C) and Step-Out (^D / /ai)
- Full Trajectory (.traj) JSON persistence compatible with Trajectory Inspector
"""

from __future__ import annotations

import difflib
import json
import re
import time
from pathlib import Path
from typing import Any, Literal

from jinja2 import Template
from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import Self

from vortexcode import __version__
from vortexcode.agent.history_processors import (
    DefaultHistoryProcessor,
    HistoryProcessor,
)
from vortexcode.agent.hooks.abstract import AbstractAgentHook, CombinedAgentHook
from vortexcode.agent.models import (
    AbstractModel,
    ColabBridgeModelConfig,
    HumanModelConfig,
    ModelConfig,
    get_model,
)
from vortexcode.agent.problem_statement import (
    MultimodalAttachmentStatement,
    ProblemStatement,
    ProblemStatementConfig,
    TextProblemStatement,
)
from vortexcode.agent.output_check import is_docs_mode
from vortexcode.environment.vortex_env import (
    FORFEIT_MARKER,
    SUBMIT_MARKER,
    VortexEnv,
    get_default_desktop_dir,
    is_binary_or_image_file,
)
from vortexcode.exceptions import (
    BlockedActionError,
    CommandTimeoutError,
    FormatError,
)
from vortexcode.plugins.base import PluginsSettings
from vortexcode.plugins.project_setup import ProjectAutoConfigurator
from vortexcode.security import redact_secrets
from vortexcode.tools.parsing import ActionOnlyParser
from vortexcode.tools.tools import ToolConfig, ToolHandler
from vortexcode.types import (
    AgentInfo,
    AgentRunResult,
    History,
    HistoryItem,
    StepOutput,
    Trajectory,
    TrajectoryStep,
)


class TemplateConfig(BaseModel):
    """Defines all Jinja2 prompt templates formatted by the agent and sent to the LM."""

    system_template: str = (
        "Ты — VortexCode, автономный ИИ-агент в терминальном харнесе.\n"
        "Отвечай на русском языке, учитывай историю диалога.\n"
        "На приветствия и общие вопросы без просьбы создать/изменить/проверить файл отвечай обычным текстом через `submit <ответ>` и НЕ вызывай файловые инструменты.\n"
        "Для реальной файловой задачи выдавай одну команду в ``` ... ``` без служебных заголовков; запрещены заглушки, TODO и pass."
    )

    instance_template: str = (
        "Рабочая папка: {{working_dir}}\n"
        "{{memory_block}}\n"
        "{{attachments_block}}\n"
        "ЗАПРОС: {{problem_statement}}\n"
        "(Open file: {{open_file}}) vortex-$"
    )

    next_step_template: str = (
        "OBSERVATION:\n"
        "{{observation}}\n"
        "(Open file: {{open_file}})\n"
        "(Current directory: {{working_dir}})\n"
        "vortex-$"
    )

    next_step_no_output_template: str = (
        "Your command ran successfully and did not produce any output.\n"
        "(Open file: {{open_file}})\n"
        "(Current directory: {{working_dir}})\n"
        "vortex-$"
    )

    next_step_truncated_observation_template: str = (
        "OBSERVATION:\n"
        "{{observation[:max_observation_length]}}\n"
        "<response clipped: {{elided_chars}} characters elided. Use head/grep/open window to inspect smaller sections.>\n"
        "(Open file: {{open_file}})\n"
        "(Current directory: {{working_dir}})\n"
        "vortex-$"
    )

    max_observation_length: int = 40_000
    disable_image_processing: bool = False

    command_cancelled_timeout_template: str = (
        "The command '{{command}}' timed out after {{timeout}} seconds. "
        "If this is an interactive service or binary, use `session_open <id> <cmd>` instead."
    )


class DefaultAgentConfig(BaseModel):
    name: str = "vortex_main"
    mode: Literal[
        "coder", "swe", "cybersec", "audit", "hybrid", "docs", "math-lean"
    ] = "coder"
    templates: TemplateConfig = Field(default_factory=TemplateConfig)
    tools: ToolConfig = Field(default_factory=ToolConfig)
    history_processors: list[HistoryProcessor] = Field(
        default_factory=lambda: [DefaultHistoryProcessor()]
    )
    model: ModelConfig = Field(default_factory=ColabBridgeModelConfig)
    max_requeries: int = 3
    max_steps: int = 40
    max_consecutive_edits: int = 3
    fail_fast: bool = False
    review_on_submit: bool = False
    type: Literal["default", "shell", "cyber"] = "default"
    role: str = "coordinator"
    allowed_tools: list[str] | None = None
    plugins: PluginsSettings = Field(default_factory=PluginsSettings)
    model_config = ConfigDict(extra="forbid")


class DefaultAgent:
    """
    Main Autonomous Agent Harness (analog of SWE-agent's `DefaultAgent` + `ShellAgent`).
    Supports SWE coding, EnIGMA cybersecurity, multimodal attachments, and human step-in/out.
    """

    def __init__(
        self,
        *,
        templates: TemplateConfig,
        tools: ToolHandler,
        history_processors: list[HistoryProcessor],
        model: AbstractModel,
        max_requeries: int = 3,
        max_steps: int = 40,
        max_consecutive_edits: int = 3,
        fail_fast: bool = False,
        mode: str = "hybrid",
        review_on_submit: bool = False,
        name: str = "vortex_main",
        role: str = "coordinator",
        allowed_tools: list[str] | None = None,
        plugins: PluginsSettings | None = None,
    ):
        self.name = name
        self.mode = mode
        self.role = role
        self.allowed_tools = allowed_tools
        self.plugins = plugins or PluginsSettings()
        self.templates = templates
        self.tools = tools
        self.history_processors = history_processors
        self.model = model
        self.max_requeries = max_requeries
        self.max_steps = max_steps
        self.max_consecutive_edits = max_consecutive_edits
        self.fail_fast = fail_fast
        self.review_on_submit = review_on_submit

        self.env: VortexEnv | None = None
        self.problem_statement: ProblemStatement | ProblemStatementConfig | None = None
        self.traj_path: Path | None = None

        self.history: History = []
        self.trajectory: Trajectory = []
        self.info: AgentInfo = {}
        self._chook = CombinedAgentHook()
        self._review_shown = False

        self._original_model: AbstractModel | None = None
        self._original_parser: Any = None
        self._recent_edit_sigs: list[tuple[str, int, int, str]] = []
        self._consecutive_file_edits: dict[str, int] = {}
        self._edited_notes: dict[str, list[str]] = {}
        self._consecutive_open_count: int = 0
        self._last_read_action: str = ""
        self._consecutive_syntax_errors: int = 0
        self._consecutive_write_errors: int = 0
        self._failed_edit_sigs: list[str] = []
        self._consecutive_noop_edits: int = 0
        self._sandbox_submit_blocks: int = 0
        self._docs_submit_blocks: int = 0
        self._last_failed_write_body: dict[str, str] = {}
        self._identical_write_streak: dict[str, int] = {}
        self._harness_repair_attempts: int = 0
        self._plugin_hooks_attached: bool = False

    @classmethod
    def from_config(cls, config: DefaultAgentConfig) -> Self:
        cfg = config.model_copy(deep=True)
        model = get_model(cfg.model, cfg.tools)
        return cls(
            name=cfg.name,
            mode=cfg.mode,
            role=cfg.role,
            allowed_tools=cfg.allowed_tools,
            plugins=cfg.plugins,
            templates=cfg.templates,
            tools=ToolHandler(cfg.tools),
            history_processors=cfg.history_processors,
            model=model,
            max_requeries=cfg.max_requeries,
            max_steps=cfg.max_steps,
            max_consecutive_edits=getattr(cfg, "max_consecutive_edits", 3),
            fail_fast=bool(getattr(cfg, "fail_fast", False)),
            review_on_submit=cfg.review_on_submit,
        )

    def add_hook(self, hook: AbstractAgentHook) -> None:
        hook.on_init(agent=self)
        self._chook.add_hook(hook)

    @property
    def messages(self) -> History:
        """Returns the history after applying all configured HistoryProcessors."""
        processed = self.history
        for processor in self.history_processors:
            processed = processor(processed)
        return processed

    def _append_history(self, item: HistoryItem) -> None:
        self.history.append(item)

    def setup(
        self,
        env: VortexEnv,
        problem_statement: ProblemStatement | ProblemStatementConfig | str,
        output_dir: Path = Path("."),
    ) -> None:
        if isinstance(problem_statement, str):
            problem_statement = TextProblemStatement(text=problem_statement)
        self.env = env
        self.problem_statement = problem_statement
        output_dir.mkdir(parents=True, exist_ok=True)
        self.traj_path = output_dir / f"{problem_statement.id}.traj"

        self.history = []
        self.trajectory = []
        self._review_shown = False
        self._recent_edit_sigs = []
        self._consecutive_file_edits = {}
        self._edited_notes = {}
        self._consecutive_open_count = 0
        self._last_read_action = ""
        self._consecutive_syntax_errors = 0
        self._failed_edit_sigs = []
        self._consecutive_noop_edits = 0
        self._sandbox_submit_blocks = 0
        self._last_failed_write_body = {}
        self._identical_write_streak = {}
        self._harness_repair_attempts = 0
        if hasattr(self.env, "apply_plugin_settings"):
            try:
                self.env.apply_plugin_settings(self.plugins)
            except Exception:
                pass
        if not self._plugin_hooks_attached and hasattr(self.env, "plugin_manager"):
            try:
                for ph in self.env.plugin_manager.collect_agent_hooks(self.env):
                    self.add_hook(ph)
                self._plugin_hooks_attached = True
            except Exception:
                pass
        if hasattr(self.env, "harness") and self.env.plugins_settings.execution_harness.enabled:
            try:
                self.env.harness.create_checkpoint()
            except Exception:
                pass
        if self.env.open_file is not None and self.env._is_system_or_stdlib_path(self.env.open_file):
            self.env.open_file = self.env._redirect_away_from_stdlib_or_staging(self.env.open_file)
        if self.env.open_file is not None and (is_binary_or_image_file(self.env.open_file) or not self.env.open_file.exists()):
            self.env.open_file = None
        # Default working dir is Desktop when running out of harness repo root
        if hasattr(self.env, "harness_root") and hasattr(self.env, "desktop_dir"):
            if self.env.cwd == self.env.harness_root or self.env.workspace_dir == self.env.harness_root:
                self.env.cwd = self.env.desktop_dir
        self.env.last_sandbox_passed = True
        self.env.last_sandbox_report = ""

        # Process any attachments declared on the problem statement
        if isinstance(problem_statement, MultimodalAttachmentStatement):
            problem_text = problem_statement.build_with_manager(self.env.attachments)
        else:
            for att_path in getattr(problem_statement, "attachments", []):
                try:
                    if str(att_path).startswith(("http://", "https://")):
                        self.env.attachments.attach_url(str(att_path))
                    else:
                        self.env.attachments.attach_path(att_path)
                except Exception:
                    pass
            problem_text = problem_statement.get_problem_statement()

        # Auto-detect file or directory paths mentioned directly inside the user's prompt
        import re as _re
        problem_text = _re.sub(r"(?i)/context\s+", "файл ", problem_text)
        self._raw_user_prompt = problem_text
        self.env.runtime_mode = self.mode
        self.env.current_task_text = problem_text

        # Parse Python tracebacks first so stdlib frames (e.g. ctypes/__init__.py) never hijack open_file
        tb_user_frame: tuple[Path, int] | None = None
        for tb_raw_path, tb_line_s in _re.findall(r'File "([^"]+)", line (\d+)', problem_text):
            if self.env._is_system_or_stdlib_path(tb_raw_path):
                continue
            p_tb = Path(tb_raw_path.strip().strip("\"'<>"))
            if not p_tb.is_absolute():
                p_tb = (self.env.cwd / p_tb).resolve()
            if self.env._is_system_or_stdlib_path(p_tb):
                continue
            p_tb_redir = self.env._redirect_away_from_stdlib_or_staging(p_tb)
            if p_tb_redir is not None and p_tb_redir.exists() and p_tb_redir.is_file():
                p_tb = p_tb_redir
            if p_tb.exists() and p_tb.is_file() and not self.env._is_system_or_stdlib_path(p_tb):
                try:
                    tb_user_frame = (p_tb.resolve(), max(1, int(tb_line_s)))
                except Exception:
                    pass

        scan_text = _re.sub(r"```[\s\S]*?```", " ", problem_text)
        scan_text = _re.sub(r"`[^`\n]+`", " ", scan_text)
        win_dir_or_file = _re.findall(r'[A-Za-z]:[\\/][^\n\r"\'<>]+', scan_text)
        linux_dir_or_file = _re.findall(
            r'(?:^|(?<=[\s"\'(<]))(/(?:home|mnt|tmp|opt|var|srv|media|run)/[^\n\r"\'<>]+)',
            scan_text,
        )
        expanded_abs_cands: list[str] = []
        for raw_c in win_dir_or_file + linux_dir_or_file:
            cleaned = raw_c.strip().strip(".,;:!?\"'<>")
            if not cleaned:
                continue
            expanded_abs_cands.append(cleaned)
            if not Path(cleaned).exists():
                m_ext_trim = _re.match(
                    r'^(.+?\.(?:py|js|ts|tsx|jsx|html|css|json|yaml|yml|toml|c|cpp|h|txt|sh|bat|ps1|md|zip|tar|gz))(?:\s+|$)',
                    cleaned,
                    flags=_re.IGNORECASE,
                )
                if m_ext_trim:
                    expanded_abs_cands.append(m_ext_trim.group(1).strip())
                else:
                    parts = cleaned.split()
                    while len(parts) > 1:
                        parts.pop()
                        probe = " ".join(parts).strip(".,;:!?\"'<>")
                        if probe and Path(probe).exists():
                            expanded_abs_cands.append(probe)
                            break
        rel_files = _re.findall(r'\b[A-Za-z0-9_.\-/\\]+\.(?:py|js|ts|html|css|json|yaml|c|cpp|txt)\b', scan_text)
        path_candidates = expanded_abs_cands + rel_files
        auto_inspected_blocks: list[str] = []
        if hasattr(self.env, "prefer_workspace_for_existing_files"):
            workspace_anchor = self.env.prefer_workspace_for_existing_files(scan_text)
            if workspace_anchor is not None:
                auto_inspected_blocks.append(
                    f"\n[ФАЙЛ ПРОЕКТА]: `{workspace_anchor}` — используйте существующий файл "
                    "рабочей папки проекта, не создавайте дубликат на Рабочем столе."
                )
        seen_paths: set[str] = set()
        for cand in path_candidates:
            cand_clean = cand.strip().strip(".,;:!?\"'<>")
            if self.env._is_system_or_stdlib_path(cand_clean):
                continue
            p_cand = Path(cand_clean)
            if not p_cand.is_absolute():
                p_cand = (self.env.cwd / p_cand).resolve()
            if self.env._is_system_or_stdlib_path(p_cand):
                continue
            p_cand_redir = self.env._redirect_away_from_stdlib_or_staging(p_cand)
            if p_cand_redir is not None and p_cand_redir.exists() and p_cand_redir.is_file():
                p_cand = p_cand_redir
            key = str(p_cand).lower()
            if key in seen_paths:
                continue
            seen_paths.add(key)
            if p_cand.exists() and p_cand.is_dir():
                try:
                    is_home_root = (p_cand.resolve() == Path.home().resolve())
                except Exception:
                    is_home_root = False
                if not self.env._is_system_or_stdlib_path(p_cand) and not is_home_root:
                    self.env.cwd = p_cand
                    auto_inspected_blocks.append(
                        f"\n[ЦЕЛЕВАЯ ПАПКА]: `{p_cand}`"
                    )
            elif p_cand.exists() and p_cand.is_file() and not is_binary_or_image_file(p_cand):
                # Prefer Desktop copy if candidate was found inside harness root,
                # unless the project workspace was explicitly activated for this task.
                if (
                    hasattr(self.env, "harness_root")
                    and hasattr(self.env, "desktop_dir")
                    and getattr(self.env, "cwd", None) != getattr(self.env, "workspace_dir", None)
                ):
                    try:
                        if self.env.harness_root in p_cand.resolve().parents:
                            desk_alt = self.env.desktop_dir / p_cand.name
                            if desk_alt.exists() and desk_alt.is_file():
                                p_cand = desk_alt.resolve()
                    except Exception:
                        pass
                self.env.open_file = p_cand
                try:
                    self.env.memory.pin_file(p_cand)
                except Exception:
                    pass
                try:
                    raw_code = p_cand.read_text(encoding="utf-8", errors="replace")
                    lint_diag = self.env._lint_content(p_cand, raw_code)
                    if lint_diag:
                        auto_inspected_blocks.append(f"\n[ЛИНТЕР {p_cand.name}]: {lint_diag}")
                except Exception:
                    pass
        mentions_desktop = bool(_re.search(r"(?i)(рабоч(?:ем|ий|его)\s+стол|desktop)", problem_text))
        pinned_list = self.env.memory.get_recent_pinned_files_across_chats()
        desk_f: Path | None = None
        if mentions_desktop:
            desktop_dir = get_default_desktop_dir()
            cand_names: list[str] = list(rel_files) + [Path(p).name for p in pinned_list]
            if self.env.open_file is not None:
                cand_names.append(self.env.open_file.name)
            if desktop_dir.exists():
                desk_resolved = desktop_dir.resolve()
                for p_str in reversed(pinned_list):
                    p_obj = Path(p_str)
                    if not p_obj.is_absolute():
                        p_obj = (self.env.workspace_dir / p_obj)
                    if p_obj.exists() and p_obj.is_file() and desk_resolved in p_obj.resolve().parents:
                        desk_f = p_obj.resolve()
                        break
                if desk_f is None:
                    for cname in cand_names:
                        base_n = Path(cname).name
                        if not base_n:
                            continue
                        probe = desktop_dir / base_n
                        if probe.exists() and probe.is_file():
                            desk_f = probe.resolve()
                            break
            if desk_f is not None:
                self.env.open_file = desk_f
                try:
                    self.env.memory.pin_file(desk_f)
                except Exception:
                    pass
                auto_inspected_blocks.append(
                    f"\n[ЦЕЛЕВОЙ ФАЙЛ НА РАБОЧЕМ СТОЛЕ]: `{desk_f}` — редактируйте и сохраняйте ИМЕННО этот файл!"
                )
            elif desktop_dir.exists():
                auto_inspected_blocks.append(f"\n[ПАПКА РАБОЧЕГО СТОЛА]: `{desktop_dir.resolve()}`")

        if tb_user_frame is not None:
            tb_user_file, tb_line_no = tb_user_frame
            if tb_user_file.parent.name == ".vortex_attachments" and desk_f is not None and desk_f.name == tb_user_file.name:
                tb_user_file = desk_f
            self.env.open_file = tb_user_file
            self.env.current_line = max(1, tb_line_no - 15)
            try:
                self.env.memory.pin_file(tb_user_file)
            except Exception:
                pass
            try:
                tb_lines = tb_user_file.read_text(encoding="utf-8", errors="replace").splitlines()
                s_ctx = max(1, tb_line_no - 12)
                e_ctx = min(len(tb_lines), tb_line_no + 12)
                numbered_snippet = "\n".join(f"{i}:{tb_lines[i - 1]}" for i in range(s_ctx, e_ctx + 1))
                auto_inspected_blocks.append(
                    f"\n[ОШИБКА TRACEBACK В ФАЙЛЕ]: `{tb_user_file}` (строка {tb_line_no}). "
                    f"НЕ редактируйте системные библиотеки Python! Исправьте ошибку именно в `{tb_user_file}`:\n"
                    + numbered_snippet
                )
            except Exception:
                pass

        if self.env.open_file is None and pinned_list:
            ordered_pins = list(reversed(pinned_list))
            if mentions_desktop:
                desktop_resolved = get_default_desktop_dir().resolve()
                ordered_pins.sort(
                    key=lambda x: 0
                    if Path(x).is_absolute() and desktop_resolved in Path(x).resolve().parents
                    else 1
                )
            for p_str in ordered_pins:
                p_pin = Path(p_str)
                if not p_pin.is_absolute():
                    p_pin = (self.env.desktop_dir / p_pin) if (hasattr(self.env, "desktop_dir") and (self.env.desktop_dir / p_pin).exists()) else (self.env.workspace_dir / p_pin)
                p_pin = p_pin.resolve()
                if self.env._is_system_or_stdlib_path(p_pin) or is_binary_or_image_file(p_pin):
                    continue
                if p_pin.exists() and p_pin.is_file():
                    self.env.open_file = p_pin
                    break

        if self.env.open_file is None and rel_files:
            desktop_dir = get_default_desktop_dir()
            for rf in rel_files:
                base_rf = Path(rf).name
                cand_desk = desktop_dir / base_rf
                cand_ws = self.env.workspace_dir / base_rf
                if cand_desk.exists() and cand_desk.is_file() and not is_binary_or_image_file(cand_desk) and not self.env._is_system_or_stdlib_path(cand_desk):
                    self.env.open_file = cand_desk.resolve()
                    break
                elif cand_ws.exists() and cand_ws.is_file() and not is_binary_or_image_file(cand_ws) and not self.env._is_system_or_stdlib_path(cand_ws):
                    self.env.open_file = cand_ws.resolve()
                    break

        try:
            is_home_cwd = (self.env.cwd.resolve() == Path.home().resolve())
        except Exception:
            is_home_cwd = False
        if self.env._is_system_or_stdlib_path(self.env.cwd) or is_home_cwd:
            self.env.cwd = getattr(self.env, "desktop_dir", self.env.workspace_dir)

        if self.env.open_file is not None and is_binary_or_image_file(self.env.open_file):
            self.env.open_file = None

        if (
            self.env.open_file is not None
            and tb_user_frame is None
            and not self.env._is_system_or_stdlib_path(self.env.open_file)
            and not is_binary_or_image_file(self.env.open_file)
            and self.env.open_file.exists()
            and self.env.open_file.is_file()
        ):
            try:
                open_txt = self.env.open_file.read_text(encoding="utf-8", errors="replace")
                open_lines = open_txt.splitlines()
                total_open = len(open_lines)
                preview_chunks: list[str] = [
                    f"\n[ОТКРЫТЫЙ ФАЙЛ В КОНТЕКСТЕ]: `{self.env.open_file}` ({total_open} строк) УЖЕ открыт! "
                    f"НЕ вызывайте `open` повторно — сразу используйте `edit` или `write_file \"{self.env.open_file}\"`!"
                ]
                lint_open = self.env._lint_content(self.env.open_file, open_txt)
                if lint_open and f"[ЛИНТЕР {self.env.open_file.name}]" not in "\n".join(auto_inspected_blocks):
                    preview_chunks.append(f"[ЛИНТЕР {self.env.open_file.name}]: {lint_open}")
                elif self.env.open_file.suffix.lower() == ".py" and total_open > 0:
                    try:
                        sb_init = self.env._run_auto_sandbox(self.env.open_file)
                        if not sb_init.passed:
                            preview_chunks.append(sb_init.summary_report)
                    except Exception:
                        pass
                if self.env.open_file.suffix.lower() in (".py", ".js", ".ts"):
                    fmap_out = self.env._handle_filemap(self.env.open_file)
                    fmap_lines = fmap_out.splitlines()[:22]
                    if fmap_lines and "No top-level" not in fmap_out:
                        preview_chunks.append("\n".join(fmap_lines))
                if total_open <= 35:
                    snippet_str = "\n".join(f"{i}:{open_lines[i - 1]}" for i in range(1, total_open + 1))[:1200]
                elif total_open > 0:
                    head_s = "\n".join(f"{i}:{open_lines[i - 1]}" for i in range(1, 13))
                    tail_s = "\n".join(f"{i}:{open_lines[i - 1]}" for i in range(max(13, total_open - 11), total_open + 1))
                    snippet_str = f"{head_s}\n... (скрыто {max(0, total_open - 24)} строк) ...\n{tail_s}"[:1200]
                else:
                    snippet_str = "(пустой файл)"
                preview_chunks.append(snippet_str)
                auto_inspected_blocks.append("\n".join(preview_chunks))
            except Exception:
                pass

        if auto_inspected_blocks:
            problem_text = problem_text + "\n" + "\n".join(auto_inspected_blocks)

        attachments_block = self.env.attachments.render_for_prompt(
            include_base64_images=False
        )
        if "No attachments currently loaded" in attachments_block:
            attachments_block = ""
        memory_block = self.env.memory.render_for_prompt(query=problem_text)
        if (
            hasattr(self.env, "plugins_settings")
            and self.env.plugins_settings.project_autoconfig.enabled
            and self.env.plugins_settings.project_autoconfig.auto_load_project_rules
        ):
            proj_rules = ProjectAutoConfigurator.load_project_rules(
                self.env.workspace_dir,
                self.env.plugins_settings.project_autoconfig.rules_file,
            )
            if proj_rules:
                memory_block = f"{memory_block}\n\n{proj_rules}".strip()

        state = self.env.get_state()
        template_vars = {
            "command_docs": self.tools.config.command_docs or "",
            "problem_statement": problem_text,
            "issue": problem_text,
            "attachments_block": attachments_block,
            "memory_block": memory_block,
            **self.tools.config.env_variables,
            **state,
            **problem_statement.get_extra_fields(),
        }

        sys_msg = Template(self.templates.system_template).render(**template_vars)
        inst_msg = Template(self.templates.instance_template).render(**template_vars)

        self._append_history(
            {
                "role": "system",
                "content": sys_msg,
                "agent": self.name,
                "message_type": "system",
            }
        )

        # Inject real multi-turn conversation history so the LLM remembers all previous user & AI turns
        # and Ollama KV-cache reuses the message prefix without re-evaluating from scratch!
        for past_msg in self.env.memory.get_chat_messages(limit=8):
            self._append_history(
                {
                    "role": past_msg["role"],
                    "content": past_msg["content"],
                    "agent": self.name,
                    "message_type": "memory_turn",
                }
            )

        self._append_history(
            {
                "role": "user",
                "content": inst_msg,
                "agent": self.name,
                "message_type": "instance",
            }
        )

        self.info = AgentInfo(
            vortex_version=__version__,
            mode=self.mode,
            attachments=self.env.attachments.list_info(),
            colab_endpoint=getattr(self.model.config, "colab_url", None),
            subagent_role=self.role,
            plugins_enabled=[
                p["name"] for p in self.env.plugin_manager.list_plugins() if p.get("enabled")
            ]
            if hasattr(self.env, "plugin_manager")
            else [],
        )
        self.save_trajectory()

    # =========================================================================
    # Human-in-the-loop Step-In / Step-Out (like SWE-agent's ShellAgent)
    # =========================================================================
    def human_step_in(self) -> None:
        self._original_model = self.model
        self._original_parser = self.tools.config.parse_function
        self.model = get_model(HumanModelConfig(catch_eof=False), self.tools.config)
        self.tools.config.parse_function = ActionOnlyParser()

    def human_step_out(self) -> None:
        if self._original_model is not None:
            self.model = self._original_model
            self.tools.config.parse_function = self._original_parser
            self._original_model = None
            self._original_parser = None

    # =========================================================================
    # Forward & Execution Step
    # =========================================================================
    def forward_with_handling(self, messages: History) -> StepOutput:
        step = StepOutput()
        n_errors = 0
        temp_messages = list(messages)

        while n_errors <= self.max_requeries:
            try:
                # Хук пользовательских плагинов: перед отправкой промпта в LLM (on_prompt).
                try:
                    from vortexcode.plugin_system import get_root_plugin_manager

                    _rpm = get_root_plugin_manager()
                    if _rpm.get_hooks("on_prompt"):
                        _new_messages = _rpm.call_hook("on_prompt", messages=list(temp_messages))
                        if isinstance(_new_messages, list):
                            temp_messages = _new_messages
                except Exception:
                    pass

                model_resp = self.model.query(temp_messages)
                thought, action = self.tools.parse_actions(model_resp)
                if self.tools.should_block_action(action):
                    raise BlockedActionError(
                        Template(self.tools.config.filter.blocklist_error_template).render(action=action)
                    )
                step.thought = thought
                step.action = action
                step.output = model_resp.get("message", "")
                step.tool_calls = model_resp.get("tool_calls")
                step.query = temp_messages
                return step
            except (FormatError, BlockedActionError) as err:
                n_errors += 1
                if n_errors > self.max_requeries:
                    step.thought = f"Exceeded max requeries ({self.max_requeries}): {err}"
                    step.action = "exit_forfeit"
                    step.done = True
                    step.exit_status = "exit_format_error"
                    return step
                temp_messages = [
                    *temp_messages,
                    {
                        "role": "user",
                        "content": f"ERROR: {err}\nPlease output a single valid command.",
                        "message_type": "observation",
                    },
                ]
        return step

    def execute_action(self, step: StepOutput) -> StepOutput:
        assert self.env is not None
        t0 = time.perf_counter()
        step.agent_role = self.role
        act_head = (step.action or "").strip().splitlines()[0] if (step.action or "").strip() else ""
        act_verb = act_head.split()[0].lower() if act_head.split() else ""
        if self.allowed_tools is not None and act_verb and act_verb not in self.allowed_tools:
            step.execution_time = 0.0
            step.state = self.env.get_state()
            step.observation = (
                f"Error: Role `{self.role}` is not permitted to invoke `{act_verb}`. "
                f"Allowed tools: {', '.join(self.allowed_tools)}"
            )
            return step
        try:
            # Хук пользовательских плагинов: перед вызовом инструмента (on_tool_call).
            try:
                from vortexcode.plugin_system import get_root_plugin_manager

                get_root_plugin_manager().call_hook(
                    "on_tool_call", action=step.action, event="before"
                )
            except Exception:
                pass

            raw_obs = self.env.communicate(step.action)
        except CommandTimeoutError:
            raw_obs = Template(self.templates.command_cancelled_timeout_template).render(
                command=step.action,
                timeout=self.tools.config.execution_timeout,
            )
            # Хук пользовательских плагинов: после вызова инструмента (on_tool_call, after).
            try:
                from vortexcode.plugin_system import get_root_plugin_manager

                get_root_plugin_manager().call_hook(
                    "on_tool_call",
                    action=step.action,
                    event="after",
                    observation=raw_obs,
                )
            except Exception:
                pass
        else:
            # Хук пользовательских плагинов: после вызова инструмента (on_tool_call, after).
            try:
                from vortexcode.plugin_system import get_root_plugin_manager

                get_root_plugin_manager().call_hook(
                    "on_tool_call",
                    action=step.action,
                    event="after",
                    observation=raw_obs,
                )
            except Exception:
                pass
        step.execution_time = round(time.perf_counter() - t0, 3)
        if (
            "SECURITY: требуется подтверждение" in raw_obs
            or "SECURITY: действие заблокировано" in raw_obs
        ):
            step.observation = raw_obs
            step.done = True
            step.exit_status = "security_confirmation_required"
            step.submission = raw_obs
            return step
        step.state = self.env.get_state()

        # Check for SUBMIT or FORFEIT
        if raw_obs.startswith(SUBMIT_MARKER):
            submission_payload = raw_obs[len(SUBMIT_MARKER) :].strip()
            docs_summary = ""
            if is_docs_mode(self.mode):
                from vortexcode.agent.output_check import verify_docs_submission

                docs_ok, _docs_checks, docs_msg = verify_docs_submission(
                    submission_payload, self.env.workspace_dir
                )
                if not docs_ok:
                    self._docs_submit_blocks += 1
                    step.observation = docs_msg
                    step.phase = "docs_verification"
                    if self._docs_submit_blocks >= 3:
                        step.done = True
                        step.exit_status = "docs_output_missing"
                        step.submission = docs_msg
                    return step
                docs_summary = docs_msg
            diff = self.env.get_diff()
            harness_cfg = getattr(getattr(self.env, "plugins_settings", None), "execution_harness", None)
            if not getattr(self.env, "last_sandbox_passed", True) and self._sandbox_submit_blocks < 2:
                self._sandbox_submit_blocks += 1
                step.observation = (
                    f"❌ ЗАПРЕЩЕНО ЗАВЕРШАТЬ ЗАДАЧУ (submit): Песочница обнаружила ошибку в файле `{self.env.open_file}`!\n"
                    f"{getattr(self.env, 'last_sandbox_report', '')}\n"
                    f"Сначала исправьте ошибку через `write_file \"{self.env.open_file}\"` или `edit`, "
                    "добейтесь ✅ от песочницы, и только потом завершайте работу!"
                )
            elif (
                harness_cfg is not None
                and harness_cfg.enabled
                and harness_cfg.auto_test
                and self.env.edited_files
                and hasattr(self.env, "harness")
            ):
                target_paths = [Path(p) for p in sorted(self.env.edited_files)]
                report = self.env.harness.verify_workspace(
                    self.env.workspace_dir,
                    target_files=target_paths,
                    run_tests=True,
                    run_id=self.info.get("run_id"),
                )
                self.info["verification"] = report.to_dict()
                step.verification_passed = report.passed
                if not report.passed and self._harness_repair_attempts < harness_cfg.max_repair_attempts:
                    self._harness_repair_attempts += 1
                    step.phase = "self_repair"
                    step.observation = (
                        f"❌ EXECUTION HARNESS (попытка {self._harness_repair_attempts}/{harness_cfg.max_repair_attempts}): "
                        "Авто-прогон линтеров/тестов провален! Исправьте ошибки по логам и повторите `submit`:\n"
                        f"{report.format_report()}"
                    )
                    return step
                if not report.passed and harness_cfg.rollback_on_failure:
                    rb_msg = self.env.harness.rollback_last()
                    step.phase = "rollback"
                    step.done = True
                    step.exit_status = "rolled_back"
                    step.submission = f"Verification failed after {self._harness_repair_attempts} repair attempts.\n{rb_msg}"
                    step.observation = f"{report.format_report()}\n{rb_msg}"
                    return step
                step.done = True
                step.exit_status = "submitted"
                step.submission = submission_payload or diff or "Task completed and verified."
                if docs_summary:
                    step.submission += "\n\nПРОВЕРКА DOCS-ФАЙЛА:\n" + docs_summary
                step.observation = f"Submitted successfully (verified):\n{step.submission}"
            elif not self.env.edited_files and self._consecutive_noop_edits > 0 and not self._review_shown:
                self._review_shown = True
                step.observation = (
                    "⚠️ ВНИМАНИЕ: В файл еще НЕ внесено ни одного изменения (No changes applied)! "
                    "Вы не можете завершить задачу без реального исправления кода. "
                    "Примените исправление через `write_file` или `edit` на нужных строках, затем вызовите `submit`."
                )
            elif self.review_on_submit and not self._review_shown and diff:
                self._review_shown = True
                step.observation = (
                    "Thank you for your work. Before finalizing your submission, please review your diff:\n"
                    f"<diff>\n{diff}\n</diff>\n"
                    "Verify all tests pass and run `submit` once more to confirm."
                )
            else:
                step.done = True
                step.exit_status = "submitted"
                step.submission = submission_payload or diff or "Task completed."
                if docs_summary:
                    step.submission += "\n\nПРОВЕРКА DOCS-ФАЙЛА:\n" + docs_summary
                step.observation = f"Submitted successfully:\n{step.submission}"
            return step

        if raw_obs.startswith(FORFEIT_MARKER):
            step.done = True
            step.exit_status = "exit_forfeit"
            step.observation = "Run forfeited."
            return step

        # If a file was created via `write_file`/`create`, finish cleanly ONLY if Sandbox passed!
        sandbox_ok = getattr(self.env, "last_sandbox_passed", True) and "ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ" not in raw_obs
        if step.action.startswith(("write_file ", "create_file ", "save_file ", "create ")) and sandbox_ok and (
            "✅ Файл `" in raw_obs or "создан" in raw_obs
        ):
            target_path = str(self.env.open_file) if self.env.open_file else ""
            note = (step.thought or "").strip()
            step.observation = raw_obs
            step.done = True
            step.exit_status = "file_created"
            step.submission = (
                f"Файл: {target_path}\nЧто сделано: {note}" if (target_path and note) else raw_obs.splitlines()[0]
            )
            return step

        # Loop guard for `write_file` / `edit` / `insert` / `str_replace_editor`
        act_first = (step.action.splitlines()[0].strip() if step.action else "")
        act_cmd = act_first.split()[0].lower() if act_first.split() else ""
        if act_cmd in ("write_file", "create_file", "save_file"):
            self._consecutive_syntax_errors = 0
            self._failed_edit_sigs.clear()
            word_route = "ЗАПРОС НА WORD" in raw_obs
            write_failed = any(
                marker in raw_obs
                for marker in (
                    "ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ",
                    "ОБНАРУЖЕНА ОШИБКА ПРИ ТЕСТОВОМ ЗАПУСКЕ",
                    "ОБНАРУЖЕНЫ СТАТИЧЕСКИЕ ОШИБКИ",
                    "СТОП ЦИКЛА WRITE_FILE",
                )
            )
            if word_route or write_failed:
                self._consecutive_write_errors += 1
            else:
                self._consecutive_write_errors = 0
            if word_route and self._consecutive_write_errors >= 2:
                step.observation = (
                    "⛔ WORD-ЗАПРОС: write_file .py запрещён. Создайте документ напрямую: "
                    "`make_docx <path.docx>` с Markdown (# заголовки, - списки, | таблицы |). "
                    "Задача остановлена, чтобы не зацикливаться на Python-скрипте."
                )
                step.done = True
                step.exit_status = "word_route_guard"
                step.submission = step.observation
                return step
            if self._consecutive_write_errors >= 3 and self.fail_fast:
                step.observation = (
                    "❌ СТОП ЦИКЛА WRITE_FILE: 3 полные перезаписи подряд завершились "
                    "ошибкой песочницы. Задача остановлена, чтобы не тратить шаги. "
                    "Последний файл не был изменён невалидным кодом. Исправьте код "
                    "вручную или начните с минимального валидного скрипта."
                )
                step.done = True
                step.exit_status = "write_error_guard"
                step.submission = step.observation
                return step
            file_key = str(self.env.open_file.resolve()) if self.env.open_file else act_first
            body_raw_lines = step.action.splitlines()[1:]
            while body_raw_lines and body_raw_lines[-1].strip() in ("```", "end_of_file", "end_of_edit", "EOF"):
                body_raw_lines.pop()
            norm_body = "\n".join(ln.rstrip() for ln in body_raw_lines).strip()
            prev_body = self._last_failed_write_body.get(file_key, "")
            is_same_write = False
            if prev_body and norm_body:
                if prev_body == norm_body:
                    is_same_write = True
                else:
                    sim = difflib.SequenceMatcher(None, prev_body[:2500], norm_body[:2500]).ratio()
                    is_same_write = sim >= 0.95
            if is_same_write:
                streak = self._identical_write_streak.get(file_key, 1) + 1
                self._identical_write_streak[file_key] = streak
                raw_obs = (
                    "⚠️ СТОП ПОВТОРА: Вы отправили точно такой же код в write_file повторно без изменений! "
                    "Исправьте строку из отчёта песочницы!\n\n" + raw_obs
                )
                if streak >= 3:
                    step.observation = raw_obs
                    step.done = True
                    step.exit_status = "edited"
                    step.submission = self._build_edit_submission(step.thought)
                    return step
            else:
                self._last_failed_write_body[file_key] = norm_body
                self._identical_write_streak[file_key] = 1
        elif act_cmd in ("edit", "insert", "str_replace_editor"):
            is_syntax_err = (
                "was NOT applied" in raw_obs
                or "rejected due to syntax error" in raw_obs
                or raw_obs.startswith("Error:")
            )
            is_noop = raw_obs.startswith("No changes applied:")
            file_key = str(self.env.open_file.resolve()) if self.env.open_file else ""
            body_raw_lines = step.action.splitlines()[1:]
            if body_raw_lines and body_raw_lines[-1].strip() in ("end_of_edit", "end_of_insert", "EOF", "end_of_file"):
                body_raw_lines = body_raw_lines[:-1]
            norm_body = "\n".join(ln.strip() for ln in body_raw_lines if ln.strip())

            if is_syntax_err:
                self._consecutive_syntax_errors += 1
                fail_sig = f"{file_key}:{act_first}:{norm_body}"
                repeated_fail = fail_sig in self._failed_edit_sigs
                self._failed_edit_sigs.append(fail_sig)
                if repeated_fail or self._consecutive_syntax_errors >= 2:
                    raw_obs = (
                        "⚠️ СТОП ЦИКЛА СИНТАКСИЧЕСКИХ ОШИБОК: Команда `edit` повторно вызвала SyntaxError! "
                        "НЕ ПОВТОРЯЙТЕ этот `edit`. Перезапишите файл целиком через:\n"
                        f'write_file "{self.env.open_file}"\n<полный валидный код>\nend_of_file\n\n'
                        + raw_obs
                    )
                if self._consecutive_syntax_errors >= 4:
                    step.observation = raw_obs
                    step.done = True
                    step.exit_status = "syntax_error_guard"
                    step.submission = self._build_edit_submission(
                        "Остановлен цикл повторных синтаксических ошибок при частичном edit."
                    )
                    return step
            elif is_noop:
                self._consecutive_syntax_errors = 0
                if self.env.edited_files and getattr(self.env, "last_sandbox_passed", True):
                    step.observation = raw_obs
                    step.done = True
                    step.exit_status = "edited"
                    step.submission = self._build_edit_submission(step.thought)
                    return step
                self._consecutive_noop_edits += 1
                if self._consecutive_noop_edits >= 3:
                    raw_obs = (
                        "⚠️ СТОП ХОЛОСТОГО РЕДАКТИРОВАНИЯ: Код в файле уже совпадает с вашей заменой (изменений = 0). "
                        f'Перезапишите файл целиком через `write_file "{self.env.open_file}"`.\n\n'
                        + raw_obs
                    )
            else:
                self._consecutive_syntax_errors = 0
                self._consecutive_noop_edits = 0
                if file_key:
                    s_line, e_line = 1, 1
                    m_rng = re.search(r"(\d+):(\d+)", act_first)
                    if m_rng:
                        s_line, e_line = int(m_rng.group(1)), int(m_rng.group(2))

                    note = (step.thought or "").strip()
                    if note:
                        self._edited_notes.setdefault(file_key, [])
                        if note not in self._edited_notes[file_key]:
                            self._edited_notes[file_key].append(note)

                    is_loop = False
                    for prev_f, ps, pe, prev_body in self._recent_edit_sigs:
                        if prev_f != file_key:
                            continue
                        overlaps = min(e_line, pe) >= max(s_line, ps)
                        if prev_body == norm_body:
                            is_loop = True
                            break
                        if overlaps and prev_body and norm_body:
                            sim = difflib.SequenceMatcher(None, prev_body[:1500], norm_body[:1500]).ratio()
                            if sim >= 0.78:
                                is_loop = True
                                break

                    self._recent_edit_sigs.append((file_key, s_line, e_line, norm_body))
                    self._consecutive_file_edits[file_key] = self._consecutive_file_edits.get(file_key, 0) + 1

                    if is_loop or (
                        self._consecutive_file_edits[file_key] >= max(2, self.max_consecutive_edits)
                        and getattr(self.env, "last_sandbox_passed", True)
                    ):
                        step.observation = raw_obs
                        step.done = True
                        step.exit_status = "edited"
                        step.submission = self._build_edit_submission(step.thought)
                        return step
        elif act_cmd in ("open", "find_file", "search_dir", "search_file", "filemap"):
            act_norm = " ".join(step.action.strip().split()).lower()
            if act_norm == self._last_read_action or act_cmd == "open":
                self._consecutive_open_count += 1
            else:
                self._consecutive_open_count = 1
            self._last_read_action = act_norm
            if self._consecutive_open_count >= 2:
                raw_obs = (
                    "⚠️ СТОП ЦИКЛА ЧТЕНИЯ: Файл уже открыт в контексте! Повторный вызов `open` ЗАПРЕЩЕН. "
                    "Немедленно выполните `write_file` или `edit <start>:<end>` (либо `submit`)!\n\n"
                    + raw_obs
                )
        elif act_cmd not in ("goto", "scroll_down", "scroll_up"):
            # Running tests, writing, or shell inspection resets consecutive loop counters cleanly
            self._consecutive_file_edits.clear()
            self._consecutive_open_count = 0
            self._last_read_action = ""

        step.observation = raw_obs
        return step

    def _build_edit_submission(self, last_thought: str = "") -> str:
        """Build a concise path + change summary when stopping cleanly after edits."""
        assert self.env is not None
        files = sorted(self.env.edited_files) or ([str(self.env.open_file)] if self.env.open_file else [])
        notes: list[str] = []
        for f in files:
            for n in self._edited_notes.get(f, []):
                if n and n not in notes:
                    notes.append(n)
        if last_thought and last_thought.strip() and last_thought.strip() not in notes:
            notes.append(last_thought.strip())
        files_str = ", ".join(files) if files else "(файл обновлён)"
        summary_str = " | ".join(notes[-3:]) if notes else "Правки успешно применены."
        return f"Файл: {files_str}\nЧто сделано: {summary_str}"

    def step(self) -> StepOutput:
        assert self.env is not None
        self._chook.on_step_start()

        step_output = self.forward_with_handling(self.messages)
        self._chook.on_actions_generated(step=step_output)

        self._append_history(
            {
                "role": "assistant",
                "content": step_output.output or f"{step_output.thought}\n```\n{step_output.action}\n```",
                "thought": step_output.thought,
                "action": step_output.action,
                "agent": self.name,
                "message_type": "action",
            }
        )

        self._chook.on_action_started(step=step_output)
        step_output = self.execute_action(step_output)
        self._chook.on_action_executed(step=step_output)

        if self.fail_fast and not step_output.done:
            observation = step_output.observation or ""
            low = observation.lower()
            failed = (
                step_output.exit_status in {
                    "write_error_guard", "syntax_error_guard", "exit_format_error",
                    "word_route_guard", "rolled_back", "docs_output_missing",
                }
                or "traceback (most recent call last)" in low
                or "command not found" in low
                or "no module named" in low
                or low.lstrip().startswith("error:")
                or "❌" in observation
            )
            if failed:
                step_output.done = True
                step_output.exit_status = "failed_fast"
                step_output.submission = (
                    "Остановлено после первой ошибки (fail-fast, экономия токенов):\n"
                    + observation.strip()[:1200]
                )

        # Format observation template
        template_vars = {
            **self.tools.config.env_variables,
            **step_output.to_template_format_dict(),
        }
        obs_str = step_output.observation or ""
        if not obs_str.strip():
            formatted_obs = Template(self.templates.next_step_no_output_template).render(**template_vars)
        elif len(obs_str) > self.templates.max_observation_length:
            elided = len(obs_str) - self.templates.max_observation_length
            formatted_obs = Template(self.templates.next_step_truncated_observation_template).render(
                max_observation_length=self.templates.max_observation_length,
                elided_chars=elided,
                **template_vars,
            )
        else:
            formatted_obs = Template(self.templates.next_step_template).render(**template_vars)

        self._append_history(
            {
                "role": "user",
                "content": formatted_obs,
                "agent": self.name,
                "message_type": "observation",
            }
        )

        traj_step: TrajectoryStep = {
            "action": step_output.action,
            "observation": step_output.observation,
            "response": step_output.output,
            "thought": step_output.thought,
            "state": step_output.state,
            "execution_time": step_output.execution_time,
            "query": step_output.query,
            "extra_info": step_output.extra_info,
        }
        self.trajectory.append(traj_step)

        self.info["model_stats"] = self.model.stats.to_dict()
        self.info["exit_status"] = step_output.exit_status
        self.info["submission"] = step_output.submission
        self.info["attachments"] = self.env.attachments.list_info()

        self.save_trajectory()
        self._chook.on_step_done(step=step_output, info=self.info)
        return step_output

    def get_trajectory_data(self) -> dict[str, Any]:
        return {
            "trajectory": self.trajectory,
            "history": self.history,
            "info": self.info,
        }

    def save_trajectory(self) -> None:
        if self.traj_path:
            self.traj_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                self.get_trajectory_data(), indent=2, ensure_ascii=False
            )
            self.traj_path.write_text(redact_secrets(payload), encoding="utf-8")

    def run(
        self,
        env: VortexEnv,
        problem_statement: ProblemStatement | ProblemStatementConfig | str,
        *,
        output_dir: Path = Path("trajectories"),
        interactive_shell: bool = False,
    ) -> AgentRunResult:
        from vortexcode.security import temporary_guard_bypass

        with temporary_guard_bypass("agent-run"):
            return self._run_impl(
                env,
                problem_statement,
                output_dir=output_dir,
                interactive_shell=interactive_shell,
            )

    def _run_impl(
        self,
        env: VortexEnv,
        problem_statement: ProblemStatement | ProblemStatementConfig | str,
        *,
        output_dir: Path = Path("trajectories"),
        interactive_shell: bool = False,
    ) -> AgentRunResult:
        self.setup(env=env, problem_statement=problem_statement, output_dir=output_dir)
        self._chook.on_run_start()

        step_output = StepOutput()
        step_count = 0
        while not step_output.done and step_count < self.max_steps:
            try:
                step_output = self.step()
                step_count += 1
            except KeyboardInterrupt:
                partial_txt = getattr(self.model, "last_streamed_text", "") or ""
                step_output.done = True
                step_output.exit_status = "interrupted_by_user"
                self.info["exit_status"] = "interrupted_by_user"
                if partial_txt:
                    self.info["submission"] = f"[Остановлено пользователем]: {partial_txt[:500]}"
                break
            except EOFError:
                if interactive_shell:
                    self.human_step_out()
                    continue
                break

        if not step_output.done and step_count >= self.max_steps:
            self.info["exit_status"] = "max_steps_reached"

        # Always persist the user prompt & AI response (even if interrupted with Esc!) into AI Memory
        try:
            raw_u = getattr(self, "_raw_user_prompt", "") or self.problem_statement.get_problem_statement()
            ai_ans = (
                self.info.get("submission")
                or getattr(self.model, "last_streamed_text", "")
                or (self.trajectory[-1].get("response") or self.trajectory[-1].get("observation") if self.trajectory else "")
                or ""
            )
            if str(ai_ans).strip():
                self.env.memory.add_turn(str(raw_u), str(ai_ans))
        except Exception:
            pass

        self.save_trajectory()
        self._chook.on_run_done(trajectory=self.trajectory, info=self.info)
        return AgentRunResult(info=self.info, trajectory=self.trajectory, history=self.history)
