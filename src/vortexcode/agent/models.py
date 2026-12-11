"""
Language Model backends for VortexCode.

Includes:
1. ColabBridgeModel (`colab_bridge`):
   - Connects to `huihui-ai/Huihui-Qwen3.8-27B-abliterated-GGUF` (`huihui-qwen:latest`) on Google Colab
   - Uses a persistent HTTP Keep-Alive session (`_HTTP_SESSION`) and `keep_alive=-1` (infinite VRAM pinning)
   - Automatically handles Cloudflare `HTTP 524` cold-start timeouts (when Ollama loads the 27B model into T4 VRAM)
     by transparently retrying until the GPU finishes warming up!
   - Automatically discovers new `trycloudflare.com` tunnel URLs if Colab is restarted.
   - Uses non-blocking threaded streaming with Windows `msvcrt` hotkey detection so pressing
     `Esc` or `Ctrl+C` in the terminal chat IMMEDIATELY stops response generation while preserving partial context in AI Memory!
2. HumanModel (`human`):
   - Interactive human-in-the-loop mode.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
from typing import Annotated, Any, Literal

import requests
from pydantic import BaseModel, ConfigDict, Field

from vortexcode.bridge.colab_connector import (
    TUNNEL_REGEX,
    auto_discover_colab_tunnel,
    is_tunnel_alive,
    load_saved_colab_url,
    read_windows_clipboard,
    save_colab_url,
)
from vortexcode.tools.tools import ToolConfig
from vortexcode.types import History

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore

try:
    import select
    import termios
    import tty
except ImportError:
    select = None  # type: ignore
    termios = None  # type: ignore
    tty = None  # type: ignore

# Global persistent HTTP session for fast Keep-Alive connections to Cloudflare tunnel
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.headers.update(
    {
        "Content-Type": "application/json",
        "Connection": "keep-alive",
        "ngrok-skip-browser-warning": "true",
    }
)


@dataclass
class InstanceStats:
    instance_cost: float = 0.0
    tokens_sent: int = 0
    tokens_received: int = 0
    api_calls: int = 0

    def to_dict(self) -> dict[str, float | int]:
        return {
            "instance_cost": self.instance_cost,
            "tokens_sent": self.tokens_sent,
            "tokens_received": self.tokens_received,
            "api_calls": self.api_calls,
        }


class HumanModelConfig(BaseModel):
    name: Literal["human"] = "human"
    catch_eof: bool = True
    type: Literal["human"] = "human"
    model_config = ConfigDict(extra="forbid")


class ColabBridgeModelConfig(BaseModel):
    name: str = "auto"
    colab_url: str = "auto"
    api_key: str = "vortex-colab-secret"
    temperature: float = 0.15
    top_p: float = 0.9
    repeat_penalty: float = 1.15
    repeat_last_n: int = 256
    max_tokens: int = 8192
    num_ctx: int = 16384
    enable_thinking: bool = False
    stream_raw_code: bool = False
    timeout: int = 180
    offline_autonomous_fallback: bool = False
    type: Literal["colab_bridge"] = "colab_bridge"
    model_config = ConfigDict(extra="forbid")


class RegistryModelConfig(BaseModel):
    name: str = "registry"
    model_id: str = ""
    temperature: float = 0.2
    top_p: float = 0.9
    max_tokens: int = 8192
    num_ctx: int = 8192
    type: Literal["registry"] = "registry"
    model_config = ConfigDict(extra="forbid")


ModelConfig = Annotated[
    ColabBridgeModelConfig | HumanModelConfig | RegistryModelConfig,
    Field(discriminator="type"),
]


class AbstractModel:
    def __init__(self, config: Any, tools: ToolConfig):
        self.config = config
        self.tools = tools
        self.stats = InstanceStats()
        self.last_streamed_text: str = ""

    def query(self, history: History, action_prompt: str = "> ") -> dict[str, Any]:
        raise NotImplementedError


class HumanModel(AbstractModel):
    def query(self, history: History, action_prompt: str = "vortex-human> ") -> dict[str, Any]:
        try:
            user_cmd = input(action_prompt)
        except EOFError:
            if getattr(self.config, "catch_eof", True):
                return {"message": "submit"}
            raise
        if user_cmd.strip() in ("/ai", "/back", "^D"):
            raise EOFError()
        return {"message": user_cmd}


class _PosixCbreakGuard:
    """Temporarily switch POSIX stdin to cbreak mode during streaming so Esc triggers immediately."""

    def __init__(self) -> None:
        self._fd: int | None = None
        self._old_attrs: Any = None

    def __enter__(self) -> _PosixCbreakGuard:
        if msvcrt is None and termios is not None and tty is not None:
            try:
                if sys.stdin and sys.stdin.isatty():
                    fd = sys.stdin.fileno()
                    self._old_attrs = termios.tcgetattr(fd)
                    self._fd = fd
                    tty.setcbreak(fd)
            except Exception:
                self._fd = None
                self._old_attrs = None
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._fd is not None and self._old_attrs is not None and termios is not None:
            try:
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_attrs)
            except Exception:
                pass


def _check_user_stop_key() -> bool:
    """Checks if the user pressed Esc (0x1b) or Ctrl+C (0x03) in Windows or POSIX terminal."""
    if msvcrt is not None:
        while msvcrt.kbhit():
            ch = msvcrt.getch()
            if ch in (b"\x1b", b"\x03"):  # Esc or Ctrl+C
                return True
        return False

    if select is not None and sys.stdin and getattr(sys.stdin, "isatty", lambda: False)():
        try:
            fd = sys.stdin.fileno()
            rlist, _, _ = select.select([fd], [], [], 0)
            while rlist:
                chunk = os.read(fd, 32)
                if not chunk:
                    break
                if b"\x03" in chunk or chunk == b"\x1b" or chunk.endswith(b"\x1b\x1b"):
                    return True
                rlist, _, _ = select.select([fd], [], [], 0)
        except Exception:
            pass
    return False


def pin_model_in_colab_gpu(endpoint: str | None = None, model_name: str = "huihui-qwen:latest") -> None:
    """
    Sends a lightweight non-blocking request with `keep_alive: -1` so Ollama on Google Colab
    loads the model into T4 GPU VRAM immediately and NEVER unloads it after 5 minutes of idle time.
    """
    def _bg() -> None:
        from vortexcode.bridge.colab_connector import ensure_colab_warmed

        url_base = (endpoint or load_saved_colab_url()[0] or "").strip().rstrip("/")
        if not url_base:
            return
        try:
            ensure_colab_warmed(url_base, model_name, timeout=160, num_ctx=4096)
        except Exception:
            pass

    threading.Thread(target=_bg, daemon=True).start()


def _write_inline_status(text: str) -> None:
    """Render a transient single-line status capped to terminal width so lines never wrap."""
    cols = max(40, shutil.get_terminal_size((80, 24)).columns)
    max_chars = max(24, cols - 12)
    clipped = text[:max_chars]
    sys.stdout.write(f"\r\x1b[2K{clipped}")
    sys.stdout.flush()


def _clear_inline_status() -> None:
    """Clear the current inline status row without scrolling vertically."""
    sys.stdout.write("\r\x1b[2K")
    sys.stdout.flush()


def format_coding_battery(
    spin_idx: int,
    lines_cnt: int,
    chars_cnt: int,
    is_done: bool = False,
) -> str:
    """Render a compact battery charge indicator for coding / LLM generation."""
    if is_done:
        return "🔋 100%"
    if chars_cnt <= 0:
        cells = ["░"] * 8
        pos = spin_idx % 7
        cells[pos] = "█"
        cells[pos + 1] = "█"
        return f"🔋 [{''.join(cells)}]"

    progress_score = chars_cnt + (lines_cnt * 24)
    pct = min(98, max(8, int(10 + 88 * (1.0 - (2.718281828 ** (-progress_score / 2600.0))))))
    filled = max(1, min(7, pct // 13))
    pulse = ("▓", "▒", "█")[spin_idx % 3]
    empty = max(0, 7 - filled)
    return f"[{'█' * filled}{pulse}{'░' * empty}] {pct}%"


class ColabBridgeModel(AbstractModel):
    """
    Queries the Google Colab LLM (`huihui-qwen:latest` / `Huihui-Qwen3.8-27B-abliterated-GGUF`)
    using persistent Keep-Alive connections, automatic Cloudflare 524 cold-start retry, and threaded streaming.
    """

    format_coding_battery = staticmethod(format_coding_battery)

    def __init__(self, config: ColabBridgeModelConfig, tools: ToolConfig):
        super().__init__(config, tools)
        self.config: ColabBridgeModelConfig = config
        self._autonomous_step_counter = 0
        self.last_streamed_text = ""
        self._last_done_reason: str = ""
        self._detected_ctx_cache: dict[str, int] = {}
        self._warmed_endpoints: set[tuple[str, str]] = set()

    def _detect_loaded_ctx(self, endpoint: str) -> int:
        """
        Inspects `/api/ps` once per endpoint so we use the loaded runner's context length
        (e.g. 2048 or 4096) without causing a cold VRAM runner reload, while maximizing code budget.
        """
        if endpoint in self._detected_ctx_cache:
            return self._detected_ctx_cache[endpoint]
        ctx = self.config.num_ctx
        try:
            r = _HTTP_SESSION.get(f"{endpoint}/api/ps", timeout=3.0)
            if r.status_code == 200:
                models = r.json().get("models") or []
                if models:
                    loaded_ctx = int(models[0].get("context_length") or 0)
                    if loaded_ctx >= 2048:
                        ctx = min(loaded_ctx, 4096)
                        self._detected_ctx_cache[endpoint] = ctx
                        return ctx
        except Exception:
            pass
        return ctx

    def _resolve_active_endpoint(self) -> tuple[str, str]:
        base = self.config.colab_url.rstrip("/")
        model_name = self.config.name

        # 1. Check saved `.vortex_memory/colab_url.json` in case it was updated
        saved_url, saved_model = load_saved_colab_url()
        if saved_url and not ("127.0.0.1:8765" in base or "localhost:8765" in base):
            base = saved_url
            if saved_model:
                model_name = saved_model

        # 2. Check if user copied a new trycloudflare.com URL into Windows Clipboard
        clip = read_windows_clipboard()
        if clip:
            m = TUNNEL_REGEX.search(clip)
            if m:
                clip_url = m.group(0).rstrip("/")
                if clip_url != base and is_tunnel_alive(clip_url, timeout=2.0):
                    save_colab_url(clip_url, model_name)
                    base = clip_url
                    self.config.colab_url = clip_url
                    sys.stdout.write(f"\n🔄 [Авто-поиск буфера обмена]: Подключен новый Colab туннель -> {clip_url}\n")
                    sys.stdout.flush()

        if "127.0.0.1:8765" in base or "localhost:8765" in base:
            try:
                r = _HTTP_SESSION.get(f"{base}/api/colab/status", timeout=2)
                if r.status_code == 200:
                    data = r.json()
                    remote_url = data.get("colab_tunnel_url")
                    if remote_url:
                        base = remote_url.rstrip("/")
                    if data.get("model_name"):
                        model_name = data["model_name"]
            except Exception:
                pass
        return base, model_name

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """
        Estimate Qwen BPE tokens accurately so Russian prompts + code never overflow `num_ctx`.
        ASCII code averages ~3.5 chars/token while Cyrillic text averages ~1.6 chars/token.
        """
        if not text:
            return 0
        non_ascii = sum(1 for ch in text if ord(ch) > 127)
        ascii_cnt = len(text) - non_ascii
        return int(ascii_cnt / 3.5 + non_ascii / 1.6) + 8

    @classmethod
    def _format_messages(cls, history: History, ctx_limit: int = 2048) -> list[dict[str, Any]]:
        items: list[dict[str, str]] = []
        for item in history:
            role = item.get("role", "user")
            if role not in ("system", "user", "assistant", "tool"):
                role = "user"
            content = item.get("content", "")
            if isinstance(content, list):
                text_parts = [p.get("text", "") for p in content if p.get("type") == "text"]
                content = "\n".join(text_parts)
            mtype = str(item.get("message_type") or "").strip()
            items.append({"role": role, "content": str(content), "mtype": mtype})

        if items and not any(m["mtype"] == "instance" for m in items):
            if items[0]["role"] == "system" and not items[0]["mtype"]:
                items[0]["mtype"] = "system"
            inst_candidate = -1
            for idx in range(len(items) - 1, -1, -1):
                if items[idx]["role"] == "user" and any(
                    mk in items[idx]["content"] for mk in ("ЗАДАЧА НА КОД:", "ЗАПРОС:")
                ):
                    inst_candidate = idx
                    break
            has_obs = any(
                m["mtype"] == "observation" or m["content"].lstrip().startswith("OBSERVATION:")
                for m in items
            )
            if inst_candidate < 0 and not has_obs:
                for idx in range(len(items) - 1, -1, -1):
                    if items[idx]["role"] == "user":
                        inst_candidate = idx
                        break
            if inst_candidate >= 0:
                items[inst_candidate]["mtype"] = "instance"
                start_i = 1 if items[0]["mtype"] == "system" else 0
                for idx in range(start_i, inst_candidate):
                    if not items[idx]["mtype"]:
                        items[idx]["mtype"] = "memory_turn"

        if ctx_limit >= 8192:
            max_prompt_tokens = min(8000, int(ctx_limit * 0.55))
        else:
            # Reserve >= 55% of `ctx_limit` strictly for output tokens (~2250+ tokens when ctx=4096)
            # so llama.cpp / Ollama never shifts/evicts KV cache mid-file or repeats loops.
            max_prompt_tokens = max(850, min(2100, int(ctx_limit * 0.45)))
        total_toks = lambda m_list: sum(cls._estimate_tokens(m["content"]) for m in m_list)

        # Step 1a: Drop oldest `memory_turn` items first so task instance & latest step stay intact
        while total_toks(items) > max_prompt_tokens:
            mem_idx = next((i for i, m in enumerate(items) if m["mtype"] == "memory_turn"), -1)
            if mem_idx < 0:
                break
            del items[mem_idx]
            if mem_idx < len(items) and items[mem_idx]["mtype"] == "memory_turn":
                del items[mem_idx]

        # Step 1b: Compact long code blocks inside older assistant messages first,
        # then compress and prune older trajectory steps so the latest observation retains its traceback.
        inst_idx = next(
            (i for i, m in enumerate(items) if m["mtype"] == "instance"),
            0 if (items and items[0]["role"] == "system") else -1,
        )

        def _compact_assistant_code(txt: str) -> str:
            lines = txt.splitlines()
            if len(lines) <= 16:
                return txt
            head_part = "\n".join(lines[:8])
            tail_part = "\n".join(lines[-5:])
            return f"{head_part}\n...[код предыдущего шага сокращен ({len(lines)} строк)]...\n{tail_part}"

        if inst_idx >= 0 and total_toks(items) > max_prompt_tokens:
            for idx in range(inst_idx + 1, max(inst_idx + 1, len(items) - 1)):
                if total_toks(items) <= max_prompt_tokens:
                    break
                if items[idx]["role"] == "assistant":
                    items[idx]["content"] = _compact_assistant_code(items[idx]["content"])

        if inst_idx >= 0 and total_toks(items) > max_prompt_tokens:
            for idx in range(inst_idx + 1, max(inst_idx + 1, len(items) - 2)):
                m = items[idx]
                if m["mtype"] == "observation" or m["role"] == "user":
                    if total_toks(items) <= max_prompt_tokens:
                        break
                    first_two = "\n".join(m["content"].splitlines()[:2])
                    suffix = "\n...[предыдущий шаг сокращен]..."
                    head_budget = max(40, 220 - len(suffix))
                    m["content"] = (first_two[:head_budget] + suffix)[:220]

            while total_toks(items) > max_prompt_tokens and len(items) - (inst_idx + 1) > 2:
                del items[inst_idx + 1 : inst_idx + 3]

        def _trim_to_budget(txt: str, target_toks: int) -> str:
            if cls._estimate_tokens(txt) <= target_toks:
                return txt
            for marker in ("ЗАДАЧА НА КОД:", "ЗАПРОС:"):
                if marker in txt:
                    prefix_part, req_part = txt.split(marker, 1)
                    tail_txt = f"{marker}{req_part}"
                    req_toks = cls._estimate_tokens(tail_txt)
                    pref_toks = max(60, target_toks - req_toks - 30)
                    pref_scale = pref_toks / max(1, cls._estimate_tokens(prefix_part))
                    budget_chars = max(80, int(len(prefix_part) * min(0.95, pref_scale * 0.90)))
                    if len(prefix_part) > budget_chars:
                        prefix_part = (
                            prefix_part[:budget_chars]
                            + "\n...[контекст сокращен под лимит токенов]...\n"
                        )
                    cand = f"{prefix_part}{tail_txt}"
                    if cls._estimate_tokens(cand) <= target_toks:
                        return cand
                    txt = cand
                    break
            scale = target_toks / max(1, cls._estimate_tokens(txt))
            avail_chars = max(220, int(len(txt) * min(0.95, scale * 0.90)))
            head_n = max(140, int(avail_chars * 0.65))
            tail_n = max(120, avail_chars - head_n)
            if len(txt) > head_n + tail_n + 60:
                return (
                    txt[:head_n]
                    + "\n...[средняя часть скрыта под лимит токенов]...\n"
                    + txt[-tail_n:]
                )
            return txt[-avail_chars:]

        # Step 1c: Trim `instance` memory prefix (keeping task intact) and latest observation head+tail
        inst_idx = next(
            (i for i, m in enumerate(items) if m["mtype"] == "instance"),
            -1,
        )
        if inst_idx >= 0 and total_toks(items) > max_prompt_tokens:
            other_toks = sum(cls._estimate_tokens(m["content"]) for i, m in enumerate(items) if i != inst_idx)
            avail_toks = max(280, max_prompt_tokens - other_toks)
            items[inst_idx]["content"] = _trim_to_budget(items[inst_idx]["content"], avail_toks)

        if items and total_toks(items) > max_prompt_tokens:
            other_toks = sum(cls._estimate_tokens(m["content"]) for m in items[:-1])
            avail_toks = max(280, max_prompt_tokens - other_toks)
            items[-1]["content"] = _trim_to_budget(items[-1]["content"], avail_toks)

        return [{"role": m["role"], "content": m["content"]} for m in items]

    def _ensure_endpoint_ready(self, endpoint: str, model_name: str) -> tuple[str | None, str]:
        """Verify tunnel liveness and ensure Ollama VRAM warmup completes before sending `/api/chat`."""
        from vortexcode.bridge.colab_connector import ensure_colab_warmed, resolve_colab_model_name

        base = (endpoint or "").strip().rstrip("/")
        if "127.0.0.1:8765" in base or "localhost:8765" in base:
            return base, model_name

        if not base:
            new_ep = self._wait_for_new_colab_tunnel("", model_name)
            if not new_ep:
                return None, model_name
            base = new_ep.rstrip("/")
            model_name = resolve_colab_model_name(base, model_name)

        key = (base, model_name)
        if key in self._warmed_endpoints:
            return base, model_name

        def _status(msg: str) -> None:
            sys.stdout.write(f"\n{msg}\n")
            sys.stdout.flush()

        ready, resolved_model, status_code = ensure_colab_warmed(
            base,
            model_name,
            timeout=160,
            num_ctx=self.config.num_ctx,
            status_cb=_status,
        )
        if status_code == "unreachable":
            new_ep = self._wait_for_new_colab_tunnel(base, model_name)
            if not new_ep:
                return None, model_name
            base = new_ep.rstrip("/")
            ready, resolved_model, status_code = ensure_colab_warmed(
                base,
                model_name,
                timeout=160,
                num_ctx=self.config.num_ctx,
                status_cb=_status,
            )

        final_model = resolved_model or model_name
        if ready:
            if status_code in ("warmed", "warmed_after_poll"):
                _status(f"✅ [Colab GPU прогрет и готов]: {final_model}")
            self._warmed_endpoints.add((base, final_model))
            self._warmed_endpoints.add((base, model_name))
            self._detected_ctx_cache.pop(base, None)
            self.config.colab_url = base
            self.config.name = final_model
            save_colab_url(base, final_model)
            return base, final_model

        return base, final_model

    @staticmethod
    def _detect_stream_repetition(text: str) -> str | None:
        """
        Detect repetitive single-line or multi-line generation loops during streaming.
        Returns truncated clean prefix before the repeated suffix, or None if healthy.
        """
        lines = text.splitlines()
        non_empty = [(idx, ln.strip()) for idx, ln in enumerate(lines) if ln.strip()]
        if len(non_empty) < 6:
            return None

        # 1. Same non-trivial line repeated >= 6 consecutive times
        last_line = non_empty[-1][1]
        if len(last_line) >= 8:
            run = 1
            for k in range(len(non_empty) - 2, -1, -1):
                if non_empty[k][1] == last_line:
                    run += 1
                else:
                    break
            if run >= 6:
                keep_idx = non_empty[len(non_empty) - run][0]
                return "\n".join(lines[: keep_idx + 1]).rstrip()

        # 2. Multi-line block (2..12 non-empty lines) repeated >= 3 consecutive times
        max_b = min(12, len(non_empty) // 3)
        for b in range(max_b, 1, -1):
            b3 = [x[1] for x in non_empty[-b:]]
            b2 = [x[1] for x in non_empty[-2 * b : -b]]
            b1 = [x[1] for x in non_empty[-3 * b : -2 * b]]
            if b3 == b2 == b1 and sum(len(s) for s in b1) >= 18:
                end_of_first_idx = non_empty[-2 * b - 1][0]
                return "\n".join(lines[: end_of_first_idx + 1]).rstrip()

        return None

    @staticmethod
    def _repair_incomplete_block(text: str) -> str:
        """Close missing `end_of_file` / `end_of_edit` / ``` markers cleanly on truncated text."""
        s = (text or "").rstrip()
        if not s:
            return s
        has_write = bool(
            re.search(r"(?m)^(?:```\w*[ \t]*)?(write_file|create_file|save_file)\s+", s)
        )
        has_edit = bool(re.search(r"(?m)^(?:```\w*[ \t]*)?edit\s+\d+:\d+", s))
        if has_write and not re.search(r"(?m)^(end_of_file|EOF)\s*$", s):
            s += "\nend_of_file"
        elif has_edit and not re.search(r"(?m)^(end_of_edit|EOF)\s*$", s):
            s += "\nend_of_edit"
        if s.count("```") % 2 == 1:
            s += "\n```"
        return s

    def _stream_ollama_chat(
        self,
        endpoint: str,
        model_name: str,
        messages: list[dict[str, Any]],
        *,
        ctx_limit: int | None = None,
        header_label: str | None = None,
        stream_raw: bool | None = None,
    ) -> str | None:
        from vortexcode.bridge.colab_connector import ensure_colab_warmed, resolve_colab_model_name

        url = f"{endpoint}/api/chat"
        active_ctx = ctx_limit or self._detect_loaded_ctx(endpoint)
        self._last_done_reason = ""
        prompt_tokens = sum(self._estimate_tokens(str(m.get("content", ""))) for m in messages)
        safe_predict = max(768, min(self.config.max_tokens, max(1024, active_ctx - prompt_tokens - 48)))

        # Pass `keep_alive: -1` so Ollama keeps the 27B model permanently pinned in T4 GPU VRAM,
        # plus `repeat_last_n=256` & dynamic `num_predict` so KV cache never shifts or loops mid-file.
        payload = {
            "model": model_name,
            "messages": messages,
            "stream": True,
            "think": self.config.enable_thinking,
            "keep_alive": -1,
            "options": {
                "num_ctx": active_ctx,
                "num_predict": safe_predict,
                "temperature": self.config.temperature,
                "top_p": self.config.top_p,
                "repeat_penalty": getattr(self.config, "repeat_penalty", 1.15),
                "repeat_last_n": getattr(self.config, "repeat_last_n", 256),
                "stop": ["<|im_end|>"],
            },
        }

        token_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        stop_event = threading.Event()
        self.last_streamed_text = ""

        def _worker() -> None:
            try:
                resp = None
                for attempt in range(2):
                    if stop_event.is_set():
                        return
                    resp = _HTTP_SESSION.post(url, json=payload, stream=True, timeout=self.config.timeout)
                    if resp.status_code == 404:
                        resp.close()
                        real_model = resolve_colab_model_name(endpoint, model_name, timeout=5.0)
                        if real_model and real_model != payload["model"]:
                            self.config.name = real_model
                            payload["model"] = real_model
                            resp = _HTTP_SESSION.post(url, json=payload, stream=True, timeout=self.config.timeout)

                    if resp.status_code == 400:
                        resp.close()
                        short_last = messages[-1]["content"][-1400:] if messages else ""
                        payload["messages"] = (
                            [messages[0], {"role": "user", "content": short_last}]
                            if len(messages) > 1
                            else [{"role": "user", "content": short_last}]
                        )
                        payload["options"]["num_predict"] = max(1024, active_ctx - self._estimate_tokens(short_last) - 256)
                        resp = _HTTP_SESSION.post(url, json=payload, stream=True, timeout=self.config.timeout)

                    if resp.status_code in (524, 502, 504) and attempt == 0:
                        resp.close()
                        token_queue.put(
                            (
                                "status",
                                f"\n⏳ [Colab GPU занят/прогревается (Cloudflare {resp.status_code}) — ожидание готовности перед 1 повтором]... ",
                            )
                        )
                        ensure_colab_warmed(endpoint, payload["model"], timeout=120, num_ctx=active_ctx)
                        time.sleep(2.0)
                        continue
                    break

                if resp is None or resp.status_code != 200:
                    self._warmed_endpoints.discard((endpoint.rstrip("/"), payload["model"]))
                    code_str = f"HTTP {resp.status_code}" if resp is not None else "No response"
                    token_queue.put(("error", code_str))
                    return

                for raw_line in resp.iter_lines():
                    if stop_event.is_set():
                        resp.close()
                        return
                    if not raw_line:
                        continue
                    try:
                        chunk = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    msg = chunk.get("message", {})
                    th = msg.get("thinking") or ""
                    token = msg.get("content") or ""
                    if th:
                        token_queue.put(("thinking", th))
                    if token:
                        token_queue.put(("token", token))
                    if chunk.get("done"):
                        token_queue.put(("done", chunk))
                        return
                token_queue.put(("done", {}))
            except Exception as exc:
                self._warmed_endpoints.discard((endpoint.rstrip("/"), payload["model"]))
                token_queue.put(("error", str(exc)))

        if msvcrt is not None:
            while msvcrt.kbhit():
                msvcrt.getch()
        elif select is not None and getattr(sys.stdin, "isatty", lambda: False)():
            try:
                fd = sys.stdin.fileno()
                while select.select([fd], [], [], 0)[0]:
                    if not os.read(fd, 1024):
                        break
            except Exception:
                pass

        raw_mode = getattr(self.config, "stream_raw_code", False) if stream_raw is None else bool(stream_raw)
        is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
        spinner_frames = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

        t0 = time.perf_counter()
        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        collected: list[str] = []
        raw_text = ""
        last_spin_ts = 0.0
        spin_idx = 0
        eval_tokens = 0
        short_lbl = model_name.split(":")[0]

        def _render_spinner(force: bool = False) -> None:
            nonlocal last_spin_ts, spin_idx
            if raw_mode or not is_tty:
                return
            now_s = time.perf_counter()
            if not force and (now_s - last_spin_ts) < 0.09:
                return
            last_spin_ts = now_s
            frame = spinner_frames[spin_idx % len(spinner_frames)]
            cur_spin = spin_idx
            spin_idx += 1
            elapsed_s = now_s - t0
            lines_cnt = raw_text.count("\n") + (1 if raw_text else 0)
            battery = format_coding_battery(cur_spin, lines_cnt, len(raw_text), is_done=False)
            if not raw_text:
                phase = "Ожидание ответа..."
            elif "write_file" in raw_text or "create_file" in raw_text or "save_file" in raw_text:
                phase = "Формирую файл..."
            elif re.search(r"(?m)^edit\s+", raw_text) or "```" in raw_text:
                phase = "Пишу и проверяю код..."
            else:
                phase = "Думаю..."
            line_msg = f"{frame} {battery} | {short_lbl} • {phase} ({lines_cnt} стр.) {elapsed_s:.1f}с | Esc-стоп"
            _write_inline_status(line_msg)

        if raw_mode:
            sys.stdout.write(header_label or f"\n🤖 [{model_name}] (Esc = стоп): ")
            sys.stdout.flush()
        elif not is_tty:
            sys.stdout.write(header_label or f"\n🤖 [{model_name}] (Esc = стоп): ")
            sys.stdout.flush()
        else:
            _render_spinner(force=True)

        with _PosixCbreakGuard():
            while True:
                if _check_user_stop_key():
                    stop_event.set()
                    self._last_done_reason = "user_stop"
                    self.last_streamed_text = raw_text.strip()
                    if is_tty and not raw_mode:
                        _clear_inline_status()
                    sys.stdout.write("\n[⏹ Ответ остановлен пользователем (Esc) — контекст сохранен в память ИИ]\n")
                    sys.stdout.flush()
                    raise KeyboardInterrupt()

                try:
                    kind, val = token_queue.get(timeout=0.08)
                except queue.Empty:
                    _render_spinner(force=False)
                    continue

                if kind == "thinking":
                    if raw_mode:
                        sys.stdout.write(f"\033[90m{val}\033[0m")
                        sys.stdout.flush()
                    else:
                        _render_spinner(force=False)
                elif kind == "token":
                    collected.append(val)
                    raw_text = "".join(collected)
                    eval_tokens += 1
                    if "\n" in val and len(raw_text) >= 160:
                        trimmed = self._detect_stream_repetition(raw_text)
                        if trimmed is not None:
                            stop_event.set()
                            elapsed = round(time.perf_counter() - t0, 2)
                            self._last_done_reason = "repetition_stopped"
                            self.stats.api_calls += 1
                            self.last_streamed_text = self._repair_incomplete_block(trimmed)
                            if is_tty and not raw_mode:
                                lines_cnt = raw_text.count("\n") + (1 if raw_text else 0)
                                _clear_inline_status()
                                sys.stdout.write(f"  ⚠️ {short_lbl} • повторение остановлено ({lines_cnt} стр., {elapsed}с)\n")
                            else:
                                sys.stdout.write(f"  ⚠️ [Зацикливание остановлено | ⏱ {elapsed}с]\n")
                            sys.stdout.flush()
                            return self.last_streamed_text
                    self.last_streamed_text = raw_text.strip()
                    if raw_mode:
                        sys.stdout.write(val)
                        sys.stdout.flush()
                    else:
                        _render_spinner(force=False)
                elif kind == "status":
                    if is_tty and not raw_mode:
                        _clear_inline_status()
                    sys.stdout.write(str(val))
                    sys.stdout.flush()
                elif kind == "done":
                    elapsed = round(time.perf_counter() - t0, 2)
                    self.stats.api_calls += 1
                    toks_cnt = eval_tokens
                    if isinstance(val, dict):
                        self._last_done_reason = str(val.get("done_reason") or "").strip().lower()
                        self.stats.tokens_sent += int(val.get("prompt_eval_count", 100))
                        toks_cnt = int(val.get("eval_count", toks_cnt or len(collected)))
                        self.stats.tokens_received += toks_cnt
                    if is_tty and not raw_mode:
                        lines_cnt = raw_text.count("\n") + (1 if raw_text else 0)
                        _clear_inline_status()
                        sys.stdout.write(
                            f"\r\x1b[2K\033[2m  ⚡ {short_lbl} • {lines_cnt} стр. • {toks_cnt} ток. • {elapsed}с\033[0m\n"
                        )
                    else:
                        sys.stdout.write(f"  [{short_lbl} | ⏱ {elapsed}с]\n")
                    sys.stdout.flush()
                    break
                elif kind == "error":
                    if is_tty and not raw_mode:
                        _clear_inline_status()
                    sys.stdout.write(f"\n[!] Ошибка связи с Colab: {val}\n")
                    sys.stdout.flush()
                    return None

        self.last_streamed_text = raw_text.strip()
        return self.last_streamed_text

    def _wait_for_new_colab_tunnel(self, dead_endpoint: str, model_name: str) -> str | None:
        """
        Automatically scans for a new Colab tunnel or waits for the user to simply press Ctrl+C
        on the new `https://*.trycloudflare.com` URL in their browser (or paste it into the console).
        """
        # First check if the current endpoint is actually still alive (e.g. just a transient timeout)
        if is_tunnel_alive(dead_endpoint, timeout=3.0):
            return dead_endpoint

        sys.stdout.write("\n🔄 [Авто-поиск сервера Colab]: Старая ссылка недоступна, ищу новый туннель...\n")
        sys.stdout.flush()

        from vortexcode.bridge.colab_connector import discover_and_prepare_colab

        found, resolved_m, _ = discover_and_prepare_colab(
            current_failed_url=dead_endpoint,
            preferred_model=model_name,
            warmup=False,
        )
        if found and found != dead_endpoint:
            sys.stdout.write(f"✅ [Авто-поиск Colab]: Автоматически найден активный сервер -> {found} (модель: {resolved_m})\n")
            sys.stdout.flush()
            self.config.colab_url = found
            self.config.name = resolved_m
            return found

        if not getattr(sys.stdin, "isatty", lambda: False)():
            sys.stdout.write("❌ [Colab]: Активный туннель не найден (неинтерактивный режим).\n")
            sys.stdout.flush()
            return None

        sys.stdout.write(
            "📡 [Ожидание ссылки Colab]: Выделите и скопируйте (Ctrl+C) новую ссылку `https://...trycloudflare.com` "
            "в окне Google Colab (или вставьте её сюда; Esc = отмена): "
        )
        sys.stdout.flush()

        typed_chars: list[str] = []
        last_beacon_check = time.time()
        ru_to_en = str.maketrans(
            "фисвуапршолдьтщзйкыегмцчняФИСВУАПРШОЛДЬТЩЗЙКЫЕГМЦЧНЯюЮЖ",
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ..:",
        )
        while True:
            try:
                if msvcrt is not None and msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        # Consume extended key scan code (arrows/Fn keys) so it doesn't corrupt typed_chars
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                        continue
                    if ch in ("\x1b", "\x03"):  # Esc or Ctrl+C
                        sys.stdout.write("\n[Отменено]\n")
                        sys.stdout.flush()
                        return None
                    if ch == "\x16":  # Ctrl+V -> grab directly from system Clipboard
                        clip_now = read_windows_clipboard()
                        m_clip = TUNNEL_REGEX.search(clip_now or "")
                        if m_clip:
                            cand_clip = m_clip.group(0).rstrip("/")
                            if is_tunnel_alive(cand_clip, timeout=4.0):
                                save_colab_url(cand_clip, model_name)
                                self.config.colab_url = cand_clip
                                sys.stdout.write(f"\n✅ [Вставлено Ctrl+V]: Подключен Colab -> {cand_clip}\n")
                                sys.stdout.flush()
                                return cand_clip
                        continue
                    if ch in ("\r", "\n"):
                        sys.stdout.write("\n")
                        sys.stdout.flush()
                        candidate_line = "".join(typed_chars).strip()
                        translated_line = candidate_line.translate(ru_to_en)
                        m = TUNNEL_REGEX.search(candidate_line) or TUNNEL_REGEX.search(translated_line)
                        if m:
                            new_u = m.group(0).rstrip("/")
                            save_colab_url(new_u, model_name)
                            self.config.colab_url = new_u
                            return new_u
                        # If console paste dropped characters (e.g. Russian keyboard layout), fall back to clipboard / auto-discover
                        clip_fb = read_windows_clipboard()
                        m_fb = TUNNEL_REGEX.search(clip_fb or "")
                        if m_fb:
                            cand_fb = m_fb.group(0).rstrip("/")
                            if is_tunnel_alive(cand_fb, timeout=4.0):
                                save_colab_url(cand_fb, model_name)
                                self.config.colab_url = cand_fb
                                return cand_fb
                        found_fb = auto_discover_colab_tunnel(current_failed_url=dead_endpoint)
                        if found_fb and found_fb != dead_endpoint:
                            self.config.colab_url = found_fb
                            return found_fb
                        typed_chars.clear()
                    elif ch == "\x08":
                        if typed_chars:
                            typed_chars.pop()
                            sys.stdout.write("\b \b")
                            sys.stdout.flush()
                    else:
                        typed_chars.append(ch)
                        sys.stdout.write(ch)
                        sys.stdout.flush()
                elif msvcrt is None and select is not None and getattr(sys.stdin, "isatty", lambda: False)():
                    rlist, _, _ = select.select([sys.stdin], [], [], 0)
                    if rlist:
                        line_in = sys.stdin.readline()
                        if not line_in:
                            sys.stdout.write("\n[Отменено]\n")
                            sys.stdout.flush()
                            return None
                        candidate_line = line_in.strip()
                        if candidate_line.lower() in ("q", "quit", "exit", "cancel", "отмена") or "\x1b" in candidate_line:
                            sys.stdout.write("\n[Отменено]\n")
                            sys.stdout.flush()
                            return None
                        translated_line = candidate_line.translate(ru_to_en)
                        m = TUNNEL_REGEX.search(candidate_line) or TUNNEL_REGEX.search(translated_line)
                        if m:
                            new_u = m.group(0).rstrip("/")
                            save_colab_url(new_u, model_name)
                            self.config.colab_url = new_u
                            return new_u
                        clip_fb = read_windows_clipboard()
                        m_fb = TUNNEL_REGEX.search(clip_fb or "")
                        if m_fb:
                            cand_fb = m_fb.group(0).rstrip("/")
                            if is_tunnel_alive(cand_fb, timeout=4.0):
                                save_colab_url(cand_fb, model_name)
                                self.config.colab_url = cand_fb
                                return cand_fb
                        found_fb = auto_discover_colab_tunnel(current_failed_url=dead_endpoint)
                        if found_fb and found_fb != dead_endpoint:
                            self.config.colab_url = found_fb
                            return found_fb
            except KeyboardInterrupt:
                sys.stdout.write("\n[Отменено]\n")
                sys.stdout.flush()
                return None

            clip = read_windows_clipboard()
            if clip:
                m = TUNNEL_REGEX.search(clip)
                if m:
                    cand_u = m.group(0).rstrip("/")
                    if cand_u != dead_endpoint and is_tunnel_alive(cand_u, timeout=2.5):
                        save_colab_url(cand_u, model_name)
                        try:
                            _HTTP_SESSION.post(
                                "http://127.0.0.1:8765/api/colab/register",
                                json={"tunnel_url": cand_u, "model_name": model_name, "backend": "colab-gpu"},
                                timeout=1.5,
                            )
                        except Exception:
                            pass
                        self.config.colab_url = cand_u
                        sys.stdout.write(f"\n✅ [Авто-перехват из буфера обмена]: Подключен новый Colab -> {cand_u}\n")
                        sys.stdout.flush()
                        return cand_u

            if time.time() - last_beacon_check > 3.0:
                last_beacon_check = time.time()
                found = auto_discover_colab_tunnel(current_failed_url=dead_endpoint)
                if found and found != dead_endpoint:
                    self.config.colab_url = found
                    sys.stdout.write(f"\n✅ [Авто-поиск Colab]: Подключен новый сервер -> {found}\n")
                    sys.stdout.flush()
                    return found

            time.sleep(0.15)

    @staticmethod
    def _needs_continuation(text: str, done_reason: str) -> bool:
        """Return True if streamed output appears truncated mid-block or stopped by length."""
        s = text.strip()
        if not s or done_reason in ("user_stop", "repetition_stopped"):
            return False

        # Check the LAST file/edit command block: if it already contains its explicit EOF marker
        # AND fences are balanced (or no fences were used), generation is finished — never loop!
        file_cmds = list(
            re.finditer(r"(?m)^(?:```\w*[ \t]*)?(write_file|create_file|save_file|edit)\s+", s)
        )
        if file_cmds:
            tail_after_last_cmd = s[file_cmds[-1].start() :]
            has_eof = bool(re.search(r"(?m)^(end_of_file|end_of_edit|EOF)\s*$", tail_after_last_cmd))
            if has_eof and (s.count("```") % 2 == 0 or "```" not in s):
                return False

        if done_reason == "length":
            return True
        if s.count("```") % 2 == 1:
            return True
        if "```" not in s and file_cmds:
            tail_after_last_cmd = s[file_cmds[-1].start() :]
            if not re.search(r"(?m)^(end_of_file|end_of_edit|EOF)\s*$", tail_after_last_cmd):
                return True
        return False

    @staticmethod
    def _prepare_clean_head(text: str) -> tuple[str, str]:
        """Trim an incomplete trailing line back to a newline and return (clean_head, tail_anchor)."""
        if not text:
            return "", ""
        lines = text.splitlines()
        if len(lines) > 1 and not text.endswith("\n"):
            last_stripped = lines[-1].strip()
            clean_endings = ("end_of_file", "end_of_edit", "EOF", "```", ")", "]", "}", ":", ";", "'", '"')
            if last_stripped and not any(last_stripped.endswith(end) for end in clean_endings):
                lines = lines[:-1]
        clean_head = "\n".join(lines).rstrip("\r\n")
        tail_lines: list[str] = []
        total_chars = 0
        for line in reversed(lines):
            if len(tail_lines) >= 18 or (total_chars + len(line) + 1 > 1100 and tail_lines):
                break
            tail_lines.append(line)
            total_chars += len(line) + 1
        return clean_head, "\n".join(reversed(tail_lines))

    @staticmethod
    def _stitch_continuation(head: str, continuation: str) -> str:
        """Merge continuation text onto clean_head, handling restarted blocks, edit headers, prose, and fence parity."""
        cont = continuation.lstrip("\r\n")
        if not cont:
            return head

        head_open_fence = head.count("```") % 2 == 1
        bare_write = ("```" not in head) and bool(re.search(r"(?m)^(write_file|create_file|save_file|edit)\s+", head))

        # Case 1: Model ignored continuation instructions and emitted a COMPLETE restarted block of the SAME kind.
        # Replace the broken incomplete head draft cleanly instead of stacking 2-5 copies!
        head_file_m = re.search(r"(?m)^(write_file|create_file|save_file)\s+(\"[^\n\"]+\"|\S+)", head)
        head_edit_m = re.search(r"(?m)^edit\s+\d+:\d+\s*$", head) if not head_file_m else None
        head_has_eof = bool(re.search(r"(?m)^(end_of_file|end_of_edit)\s*$", head))
        cont_file_m = re.search(r"(?m)^(write_file|create_file|save_file)\s+(\"[^\n\"]+\"|\S+)[ \t]*\n", cont)
        cont_edit_m = re.search(r"(?m)^edit\s+\d+:\d+[ \t]*\n", cont)

        restarted_m = None
        restarted_end_pat = None
        if head_file_m and not head_has_eof and cont_file_m:
            restarted_m, restarted_end_pat = cont_file_m, r"(?m)^end_of_file\s*$"
        elif head_edit_m and not head_has_eof and cont_edit_m:
            restarted_m, restarted_end_pat = cont_edit_m, r"(?m)^end_of_edit\s*$"

        if restarted_m and restarted_end_pat:
            after_cont_cmd = cont[restarted_m.start() :]
            if re.search(restarted_end_pat, after_cont_cmd):
                prefix_before_fence = cont[: restarted_m.start()].rstrip()
                has_cont_open = bool(re.search(r"```[a-zA-Z0-9_-]*\s*$", prefix_before_fence))
                if not has_cont_open:
                    rebuilt = (f"{prefix_before_fence}\n" if prefix_before_fence else "") + "```\n" + after_cont_cmd.strip()
                else:
                    rebuilt = cont.strip()
                if rebuilt.count("```") % 2 == 1:
                    rebuilt = rebuilt.rstrip() + "\n```"
                return rebuilt

        cont_lines = cont.splitlines()

        # Case 2: Model emitted prose (`DISCUSSION\n...`) followed within first 8 lines by an opening ``` fence
        # OR a restarted partial `write_file`/`edit 1:999` header when head is already mid-file.
        head_has_any_cmd = bool(head_file_m or head_edit_m)
        header_cut_idx = 0
        for idx, raw_ln in enumerate(cont_lines[:10]):
            s_ln = raw_ln.strip()
            if re.match(r"^```[a-zA-Z0-9_-]*\s*$", s_ln) and (head_open_fence or bare_write):
                preamble = " ".join(x.strip() for x in cont_lines[:idx] if x.strip())
                if not preamble or re.match(r"^(DISCUSSION|THOUGHT|Продолжа|Заверша|Вот\b)", preamble, re.IGNORECASE):
                    header_cut_idx = idx + 1
                    continue
            if re.match(r"^(write_file|create_file|save_file)\s+(\"[^\n\"]+\"|\S+)\s*$", s_ln) and head_has_any_cmd:
                header_cut_idx = idx + 1
                break
            if re.match(r"^edit\s+\d+:\d+\s*$", s_ln) and head_has_any_cmd:
                header_cut_idx = idx + 1
                break
        if header_cut_idx > 0:
            cont_lines = cont_lines[header_cut_idx:]

        # Normalize end marker to match head command (`write_file` -> `end_of_file`, `edit` -> `end_of_edit`)
        if head_file_m:
            cont_lines = [("end_of_file" if ln.strip() == "end_of_edit" else ln) for ln in cont_lines]
        elif head_edit_m:
            cont_lines = [("end_of_edit" if ln.strip() == "end_of_file" else ln) for ln in cont_lines]

        if bare_write and cont_lines and cont_lines[-1].strip() == "```":
            cont_lines = cont_lines[:-1]

        while cont_lines and not cont_lines[0].strip():
            cont_lines = cont_lines[1:]

        head_lines = head.splitlines()
        overlap = 0
        trivial_singles = {"", "{", "}", "(", ")", "[", "]", "pass", "return", "break", "continue", "else:", "try:", "finally:"}

        # Check exact suffix overlap first (k lines from head[-k:] == cont[:k])
        max_k = min(18, len(head_lines), len(cont_lines))
        for k in range(max_k, 0, -1):
            h_slice = [ln.rstrip() for ln in head_lines[-k:]]
            c_slice = [ln.rstrip() for ln in cont_lines[:k]]
            if h_slice == c_slice:
                if k == 1:
                    s0 = h_slice[0].strip()
                    if s0 in trivial_singles or (len(s0) <= 3 and "=" not in s0):
                        continue
                overlap = k
                break

        # If not aligned at index 0 (e.g. `edit 1:999` restarted 15 lines earlier in the same function),
        # scan cont_lines[:30] for where head's last distinctive lines reappear and slice right after them!
        if overlap == 0 and head_lines and cont_lines:
            last_h = head_lines[-1].rstrip()
            last_h_s = last_h.strip()
            if len(head_lines) >= 2:
                pair_h = [head_lines[-2].rstrip(), last_h]
                for j in range(len(cont_lines[:30]) - 1):
                    if [cont_lines[j].rstrip(), cont_lines[j + 1].rstrip()] == pair_h:
                        overlap = j + 2
                        break
            if overlap == 0 and last_h_s and last_h_s not in trivial_singles and len(last_h_s) >= 8:
                for j in range(min(30, len(cont_lines))):
                    if cont_lines[j].rstrip() == last_h:
                        overlap = j + 1
                        break

        remaining = cont_lines[overlap:]
        if not remaining:
            return head

        merged = head.rstrip("\r\n") + "\n" + "\n".join(remaining)

        # Ensure fence parity when head had an open fence and continuation concluded cleanly
        if head_open_fence and merged.count("```") % 2 == 1:
            if re.search(r"(?m)^(end_of_file|end_of_edit)\s*$", "\n".join(remaining)):
                merged = merged.rstrip("\r\n") + "\n```"

        return merged

    def _complete_truncated_response(
        self,
        endpoint: str,
        model_name: str,
        base_messages: list[dict[str, Any]],
        initial_text: str,
        ctx_limit: int,
    ) -> str:
        """Auto-continue truncated code generation so files are not cut off mid-line or looped."""
        full_text = initial_text
        if self._last_done_reason == "repetition_stopped":
            self.last_streamed_text = self._repair_incomplete_block(full_text)
            return self.last_streamed_text

        max_rounds = 4
        for round_idx in range(1, max_rounds + 1):
            # Fast local repair: if model finished `end_of_file`/`end_of_edit` cleanly and only missed closing ```
            if (
                self._last_done_reason != "length"
                and full_text.count("```") % 2 == 1
                and re.search(r"(?m)^(end_of_file|end_of_edit)\s*$", full_text)
            ):
                full_text = full_text.rstrip() + "\n```"
                break

            if not self._needs_continuation(full_text, self._last_done_reason):
                break
            clean_head, tail_anchor = self._prepare_clean_head(full_text)
            if not tail_anchor:
                break

            sys_msg = base_messages[0] if base_messages and base_messages[0].get("role") == "system" else None
            orig_req = base_messages[-1]["content"] if base_messages else ""
            for marker in ("ЗАДАЧА НА КОД:", "ЗАПРОС:"):
                if marker in orig_req:
                    orig_req = marker + orig_req.split(marker, 1)[1]
                    break
            orig_req = orig_req[:900]

            is_edit_cmd = bool(re.search(r"(?m)^edit\s+\d+:\d+", clean_head)) and not bool(
                re.search(r"(?m)^(write_file|create_file|save_file)\s+", clean_head)
            )
            end_marker = "end_of_edit" if is_edit_cmd else "end_of_file"

            head_preview = clean_head[-2400:] if len(clean_head) > 2400 else clean_head
            cont_user_prompt = (
                "Твой ответ оборвался. Последние строки уже написанного тобой фрагмента:\n"
                f"--- КОНЕЦ ХВОСТА ---\n{tail_anchor}\n--- КОД НЕ ЗАКРЫТ ---\n\n"
                "ЗАПРЕЩЕНО:\n"
                "- писать служебные метки, начинать заново `write_file` или `edit`, открывать ``` заново, повторять уже написанный код.\n"
                "НУЖНО ТОЛЬКО:\n"
                f"- продолжить СТРОГО со следующей строки после хвоста, дописать остаток до конца, поставить `{end_marker}` и закрыть ```."
            )
            cont_messages: list[dict[str, Any]] = []
            if sys_msg:
                cont_messages.append({"role": "system", "content": sys_msg["content"][:1000]})
            cont_messages.append({"role": "user", "content": orig_req})
            cont_messages.append({"role": "assistant", "content": head_preview})
            cont_messages.append({"role": "user", "content": cont_user_prompt})

            cont_chunk = self._stream_ollama_chat(
                endpoint,
                model_name,
                cont_messages,
                ctx_limit=ctx_limit,
                header_label=f"\n🔄 [{model_name} | авто-допись {round_idx}/{max_rounds}] (Esc = стоп): ",
            )
            if not cont_chunk:
                full_text = self._repair_incomplete_block(full_text)
                break

            merged = self._stitch_continuation(clean_head, cont_chunk)
            rep = self._detect_stream_repetition(merged)
            if rep is not None:
                full_text = self._repair_incomplete_block(rep)
                break
            has_eof = bool(re.search(r"(?m)^(end_of_file|end_of_edit)\s*$", merged))
            if len(merged.strip()) <= len(clean_head.strip()) + 8 and not has_eof:
                full_text = self._repair_incomplete_block(merged)
                break
            full_text = merged
            if self._last_done_reason == "repetition_stopped":
                full_text = self._repair_incomplete_block(full_text)
                break

        self.last_streamed_text = full_text.strip()
        return self.last_streamed_text

    def _stream_free_router_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        preferred_model: str | None = None,
        header_label: str | None = None,
        stream_raw: bool | None = None,
    ) -> tuple[str | None, str]:
        """Stream a completion via the multi-provider FreeLLMRouter with spinner & Esc-stop."""
        from vortexcode.bridge.free_llm_router import get_free_router

        router = get_free_router()
        token_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        stop_event = threading.Event()
        self.last_streamed_text = ""

        def _worker() -> None:
            try:
                res = router.chat_completion(
                    messages,
                    temperature=self.config.temperature,
                    max_tokens=self.config.max_tokens,
                    preferred_model=preferred_model,
                    stream=True,
                    stop_event=stop_event,
                    on_token=lambda tok: token_queue.put(("token", tok)),
                    on_thinking=lambda th: token_queue.put(("thinking", th)),
                    on_status=lambda st: token_queue.put(("status", st)),
                )
                token_queue.put(("done", res))
            except KeyboardInterrupt:
                token_queue.put(("cancelled", None))
            except Exception as exc:
                token_queue.put(("error", str(exc)))

        if msvcrt is not None:
            while msvcrt.kbhit():
                msvcrt.getch()
        elif select is not None and getattr(sys.stdin, "isatty", lambda: False)():
            try:
                fd = sys.stdin.fileno()
                while select.select([fd], [], [], 0)[0]:
                    if not os.read(fd, 1024):
                        break
            except Exception:
                pass

        raw_mode = getattr(self.config, "stream_raw_code", False) if stream_raw is None else bool(stream_raw)
        is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
        spinner_frames = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

        t0 = time.perf_counter()
        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        collected: list[str] = []
        raw_text = ""
        last_spin_ts = 0.0
        spin_idx = 0
        eval_tokens = 0
        pref_spec = (preferred_model or router.get_preferred_model() or "auto").strip()
        short_lbl = pref_spec.split(":")[-1][:20] or "free-pool"
        used_label = short_lbl
        status_hint = ""

        def _render_spinner(force: bool = False) -> None:
            nonlocal last_spin_ts, spin_idx
            if raw_mode or not is_tty:
                return
            now_s = time.perf_counter()
            if not force and (now_s - last_spin_ts) < 0.09:
                return
            last_spin_ts = now_s
            frame = spinner_frames[spin_idx % len(spinner_frames)]
            cur_spin = spin_idx
            spin_idx += 1
            elapsed_s = now_s - t0
            lines_cnt = raw_text.count("\n") + (1 if raw_text else 0)
            battery = format_coding_battery(cur_spin, lines_cnt, len(raw_text), is_done=False)
            if not raw_text:
                phase = status_hint or "Запрос к Free API..."
            elif "write_file" in raw_text or "create_file" in raw_text or "save_file" in raw_text:
                phase = "Формирую файл..."
            elif re.search(r"(?m)^edit\s+", raw_text) or "```" in raw_text:
                phase = "Пишу и проверяю код..."
            else:
                phase = "Думаю..."
            line_msg = f"{frame} {battery} | {short_lbl} • {phase} ({lines_cnt} стр.) {elapsed_s:.1f}с | Esc-стоп"
            _write_inline_status(line_msg)

        if raw_mode or not is_tty:
            sys.stdout.write(header_label or f"\n🤖 [{short_lbl}] (Esc = стоп): ")
            sys.stdout.flush()
        else:
            _render_spinner(force=True)

        with _PosixCbreakGuard():
            while True:
                if _check_user_stop_key():
                    stop_event.set()
                    self._last_done_reason = "user_stop"
                    self.last_streamed_text = raw_text.strip()
                    if is_tty and not raw_mode:
                        _clear_inline_status()
                    sys.stdout.write("\n[⏹ Ответ остановлен пользователем (Esc) — контекст сохранен в память ИИ]\n")
                    sys.stdout.flush()
                    raise KeyboardInterrupt()

                try:
                    kind, val = token_queue.get(timeout=0.08)
                except queue.Empty:
                    _render_spinner(force=False)
                    continue

                if kind == "thinking":
                    if raw_mode:
                        sys.stdout.write(f"\033[90m{val}\033[0m")
                        sys.stdout.flush()
                    else:
                        _render_spinner(force=False)
                elif kind == "token":
                    collected.append(val)
                    raw_text = "".join(collected)
                    eval_tokens += 1
                    status_hint = ""
                    if "\n" in val and len(raw_text) >= 160:
                        trimmed = self._detect_stream_repetition(raw_text)
                        if trimmed is not None:
                            stop_event.set()
                            elapsed = round(time.perf_counter() - t0, 2)
                            self._last_done_reason = "repetition_stopped"
                            self.stats.api_calls += 1
                            self.last_streamed_text = self._repair_incomplete_block(trimmed)
                            if is_tty and not raw_mode:
                                lines_cnt = raw_text.count("\n") + (1 if raw_text else 0)
                                _clear_inline_status()
                                sys.stdout.write(f"  ⚠️ {used_label} • повторение остановлено ({lines_cnt} стр., {elapsed}с)\n")
                            else:
                                sys.stdout.write(f"  ⚠️ [Зацикливание остановлено | ⏱ {elapsed}с]\n")
                            sys.stdout.flush()
                            return self.last_streamed_text, used_label
                    self.last_streamed_text = raw_text.strip()
                    if raw_mode:
                        sys.stdout.write(val)
                        sys.stdout.flush()
                    else:
                        _render_spinner(force=False)
                elif kind == "status":
                    raw_st = str(val).strip()
                    m_sw = re.search(r"переключение на\s+([^\]\s]+)", raw_st)
                    if m_sw:
                        target_lbl = m_sw.group(1).split("/")[-1][:20]
                        short_lbl = target_lbl or short_lbl
                        used_label = short_lbl
                        status_hint = "переключение..."
                    elif raw_st:
                        status_hint = raw_st[:24]
                    if is_tty and not raw_mode:
                        _render_spinner(force=True)
                elif kind == "done":
                    elapsed = round(time.perf_counter() - t0, 2)
                    self.stats.api_calls += 1
                    if isinstance(val, dict):
                        used_label = str(val.get("node_id") or val.get("model") or short_lbl)
                        if not raw_text and val.get("content"):
                            raw_text = str(val["content"])
                        self._last_done_reason = str(val.get("done_reason") or "stop").strip().lower()
                        self.stats.tokens_sent += int(val.get("prompt_tokens") or 100)
                        toks_cnt = int(val.get("completion_tokens") or eval_tokens or max(1, len(raw_text) // 4))
                        self.stats.tokens_received += toks_cnt
                    else:
                        toks_cnt = eval_tokens
                    if is_tty and not raw_mode:
                        lines_cnt = raw_text.count("\n") + (1 if raw_text else 0)
                        _clear_inline_status()
                        sys.stdout.write(
                            f"\r\x1b[2K\033[2m  ⚡ {used_label} • {lines_cnt} стр. • {toks_cnt} ток. • {elapsed}с\033[0m\n"
                        )
                    else:
                        sys.stdout.write(f"  [{used_label} | ⏱ {elapsed}с]\n")
                    sys.stdout.flush()
                    break
                elif kind == "cancelled":
                    if is_tty and not raw_mode:
                        _clear_inline_status()
                    raise KeyboardInterrupt()
                elif kind == "error":
                    if is_tty and not raw_mode:
                        _clear_inline_status()
                    sys.stdout.write(f"\n[!] Ошибка Free LLM Router: {val}\n")
                    sys.stdout.flush()
                    return None, used_label

        self.last_streamed_text = raw_text.strip()
        return self.last_streamed_text, used_label

    def _query_free_llm_pool(self, history: History) -> dict[str, Any]:
        """Run inference through the multi-provider FreeLLMRouter with automatic continuation."""
        ctx_limit = max(16384, int(getattr(self.config, "num_ctx", 16384) or 16384))
        messages = self._format_messages(history, ctx_limit=ctx_limit)
        pref_model = (getattr(self.config, "name", "") or "").strip()
        if pref_model.lower() in ("auto", "huihui-qwen:latest", "huihui-coder:latest"):
            pref_model = ""
        text, used_label = self._stream_free_router_chat(messages, preferred_model=pref_model or None)
        if text:
            # Keep asking the model to finish the block until it is complete.
            # A single round is not enough: the continuation itself can be cut
            # by the output-token limit, leaving the file truncated mid-function.
            for _round in range(3):
                if self._last_done_reason == "repetition_stopped":
                    break
                if not self._needs_continuation(text, self._last_done_reason):
                    break
                clean_head, tail_anchor = self._prepare_clean_head(text)
                if not tail_anchor:
                    break
                is_edit_cmd = bool(
                    re.search(r"(?m)^(?:```\w*[ \t]*)?edit\s+\d+:\d+", clean_head)
                ) and not bool(
                    re.search(r"(?m)^(?:```\w*[ \t]*)?(write_file|create_file|save_file)\s+", clean_head)
                )
                end_marker = "end_of_edit" if is_edit_cmd else "end_of_file"
                cont_messages = list(messages) + [
                    {"role": "assistant", "content": clean_head[-3000:]},
                    {
                        "role": "user",
                        "content": (
                            f"Продолжи СТРОГО со следующей строки после хвоста:\n{tail_anchor}\n"
                            f"Допиши остаток кода, поставь `{end_marker}` и закрой ```."
                        ),
                    },
                ]
                cont_chunk, _ = self._stream_free_router_chat(
                    cont_messages,
                    preferred_model=used_label,
                    header_label=f"\n🔄 [{used_label} | авто-допись {_round + 1}/3] (Esc = стоп): ",
                )
                if not cont_chunk:
                    break
                merged = self._stitch_continuation(clean_head, cont_chunk)
                has_eof = bool(re.search(r"(?m)^(end_of_file|end_of_edit)\s*$", merged))
                text = merged
                if has_eof and not self._needs_continuation(text, "stop"):
                    break
            if self._needs_continuation(text, "stop"):
                text = self._repair_incomplete_block(text)
            self.last_streamed_text = text.strip()
            return {"message": self.last_streamed_text}

        if self.config.offline_autonomous_fallback:
            return self._offline_autonomous_step(history)
        return {"message": "submit [Бесплатные LLM API временно перегружены — проверьте сеть или /models]"}

    def query(self, history: History, action_prompt: str = "> ") -> dict[str, Any]:
        raw_cfg_url = (getattr(self.config, "colab_url", "") or "").strip().rstrip("/")
        if raw_cfg_url.lower() in ("", "auto", "free", "pool"):
            return self._query_free_llm_pool(history)

        endpoint, model_name = self._resolve_active_endpoint()
        ep_low = (endpoint or "").strip().lower()
        if not endpoint or ep_low in ("auto", "free", "pool"):
            return self._query_free_llm_pool(history)

        if "127.0.0.1:8765" in endpoint or "localhost:8765" in endpoint:
            return self._query_free_llm_pool(history)

        if not is_tunnel_alive(endpoint, timeout=2.5):
            return self._query_free_llm_pool(history)

        ready_ep, model_name = self._ensure_endpoint_ready(endpoint, model_name)
        if not ready_ep:
            return self._query_free_llm_pool(history)

        endpoint = ready_ep
        ctx_limit = self._detect_loaded_ctx(endpoint)
        messages = self._format_messages(history, ctx_limit=ctx_limit)

        streamed_text = self._stream_ollama_chat(endpoint, model_name, messages, ctx_limit=ctx_limit)
        if streamed_text:
            streamed_text = self._complete_truncated_response(
                endpoint, model_name, messages, streamed_text, ctx_limit
            )
            return {"message": streamed_text}

        # Fallback seamlessly to the Free LLM API pool if the Colab tunnel fails mid-request
        sys.stdout.write("\n⚡ [Colab туннель недоступен -> автоматическое переключение на Free LLM API Pool]\n")
        sys.stdout.flush()
        return self._query_free_llm_pool(history)

    def _offline_autonomous_step(self, history: History) -> dict[str, Any]:
        self._autonomous_step_counter += 1
        self.stats.api_calls += 1
        return {"message": "```\nsubmit Offline mode.\n```"}


class RegistryModel(AbstractModel):
    """Route chat/agent requests through the unified AI Model Center registry."""

    def __init__(self, config: RegistryModelConfig, tools: ToolConfig):
        super().__init__(config, tools)
        self.config: RegistryModelConfig = config

    @staticmethod
    def _to_messages(history: History) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for item in history or []:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "user").strip().lower()
            if role not in ("system", "user", "assistant", "tool"):
                role = "user"
            content = item.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    str(part.get("text", "")) if isinstance(part, dict) else str(part)
                    for part in content
                )
            text = str(content)
            if not text.strip():
                continue
            messages.append({"role": role, "content": text})
        return messages

    def query(self, history: History, action_prompt: str = "> ") -> dict[str, Any]:
        from vortexcode.formatting import StreamSanitizer, ThinkingSpinner, clean_model_text, contains_tool_command
        from vortexcode.model_center import get_center

        messages = self._to_messages(history)
        center = get_center()
        model_id = self.config.model_id or None
        self.stats.api_calls += 1
        parts: list[str] = []
        sanitizer = StreamSanitizer()
        spinner = ThinkingSpinner("Vortex думает").start()
        first_chunk = True
        try:
            for chunk in center.stream_chat(
                messages,
                model_id=model_id,
                temperature=self.config.temperature,
                top_p=self.config.top_p,
                max_tokens=self.config.max_tokens,
            ):
                if first_chunk and chunk:
                    spinner.stop()
                    first_chunk = False
                parts.append(chunk)
                sys.stdout.write(sanitizer.feed(chunk))
                sys.stdout.flush()
            spinner.stop()
            tail = sanitizer.finish()
            if tail:
                sys.stdout.write(tail)
            sys.stdout.flush()
            raw_text = "".join(parts).strip()
            if not raw_text:
                raise RuntimeError("Модель вернула пустой ответ.")
            cleaned = clean_model_text(raw_text) or raw_text
            self.last_streamed_text = cleaned
            try:
                self.stats.tokens_received += max(1, len(cleaned) // 4)
            except Exception:
                pass
            return {"message": raw_text if contains_tool_command(raw_text) else cleaned}
        except KeyboardInterrupt:
            spinner.stop()
            raw_text = "".join(parts).strip()
            text = clean_model_text(raw_text)
            sys.stdout.write("\n⏹️ [Генерация остановлена]\n")
            sys.stdout.flush()
            return {"message": text or "submit [Генерация остановлена пользователем.]"}
        except Exception as exc:
            spinner.stop()
            if "".join(parts).strip():
                raw_text = "".join(parts).strip()
                self.last_streamed_text = clean_model_text(raw_text) or raw_text
                return {"message": raw_text}
            sys.stdout.write(
                f"\n⚠️ [Модель {model_id or 'active'} недоступна: {exc}. "
                "Переключаюсь на Free LLM API Pool.]\n"
            )
            sys.stdout.flush()
            try:
                result = center.chat(
                    messages,
                    model_id="free-router:auto",
                    temperature=self.config.temperature,
                    top_p=self.config.top_p,
                    max_tokens=self.config.max_tokens,
                )
                text = clean_model_text(str(result.get("content") or ""))
                self.last_streamed_text = text
                return {"message": text}
            except Exception as fallback_exc:
                return {
                    "message": (
                        "submit [Модель и Free LLM API Pool недоступны. "
                        f"Причина: {exc}; резерв: {fallback_exc}]"
                    )
                }


def get_model(config: ModelConfig, tools: ToolConfig) -> AbstractModel:
    if config.type == "human":
        return HumanModel(config, tools)
    if config.type == "registry":
        return RegistryModel(config, tools)
    return ColabBridgeModel(config, tools)
