"""
Google Colab Local LLM Connector, Auto-Discovery Engine & Reverse Job Queue Manager.

Supports 4 automatic ways to discover and connect a Google Colab GPU with local VortexCode:
1. Persistent `.vortex_memory/colab_url.json` + Local Client Port (`http://127.0.0.1:8765/api/colab/register`)
2. Browser-to-Localhost Webhook (`fetch("http://127.0.0.1:8765/api/colab/register")`) from Colab notebook JS
3. Cloud Auto-Beacon (`https://ntfy.sh/vortexcode_colab_1_nevinnyi`)
4. Windows Clipboard Auto-Sniffer (`ctypes` Win32 Clipboard) — just pressing `Ctrl+C` on a `trycloudflare.com` link in the browser automatically binds it!
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from vortexcode import CONFIG_DIR, REPO_ROOT

TUNNEL_REGEX = re.compile(r"https://[a-zA-Z0-9\-]+\.(?:trycloudflare\.com|ngrok-free\.app|ngrok\.io|loca\.lt)")
CLOUD_BEACON_TOPIC = "vortexcode_colab_1_nevinnyi"
COLAB_STATE_FILE = REPO_ROOT / ".vortex_memory" / "colab_url.json"
DEFAULT_ACTIVE_TUNNEL = ""

_DOH_LOCK = threading.Lock()
_DOH_TLS_LOCAL = threading.local()
_DOH_CACHE: dict[str, tuple[float, list[str]]] = {}
_DOH_SESSION = requests.Session()
_TUNNEL_DNS_SUFFIXES = (".trycloudflare.com", ".ngrok-free.app", ".ngrok.io", ".loca.lt")


def _doh_lookup_ipv4(host: str) -> list[str]:
    """Resolve tunnel hostname via Cloudflare DoH when Windows/ISP DNS fails or negatively caches NXDOMAIN."""
    now = time.time()
    with _DOH_LOCK:
        cached = _DOH_CACHE.get(host)
        if cached and (now - cached[0]) < 120.0:
            return list(cached[1])

    if getattr(_DOH_TLS_LOCAL, "active", False):
        return []

    _DOH_TLS_LOCAL.active = True
    try:
        for endpoint in (
            f"https://cloudflare-dns.com/dns-query?name={host}&type=A",
            f"https://mozilla.cloudflare-dns.com/dns-query?name={host}&type=A",
        ):
            try:
                r = _DOH_SESSION.get(endpoint, headers={"Accept": "application/dns-json"}, timeout=3.5)
                if r.status_code == 200:
                    data = r.json()
                    ips = [
                        str(ans.get("data")).strip()
                        for ans in (data.get("Answer") or [])
                        if ans.get("type") == 1 and ans.get("data")
                    ]
                    if ips:
                        with _DOH_LOCK:
                            _DOH_CACHE[host] = (now, ips)
                        return ips
            except Exception:
                continue
    finally:
        _DOH_TLS_LOCAL.active = False
    return []


def install_trycloudflare_dns_fallback() -> None:
    """Install idempotent Cloudflare DoH fallback on `socket.getaddrinfo` for Colab tunnel domains."""
    if not hasattr(socket, "_vortex_orig_getaddrinfo"):
        socket._vortex_orig_getaddrinfo = socket.getaddrinfo  # type: ignore[attr-defined]
    orig_getaddrinfo = socket._vortex_orig_getaddrinfo  # type: ignore[attr-defined]

    def _vortex_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        try:
            return orig_getaddrinfo(host, port, family, type, proto, flags)
        except socket.gaierror:
            host_s = host.decode("ascii", errors="ignore") if isinstance(host, bytes) else str(host or "")
            host_low = host_s.strip().lower()
            if host_low.endswith(_TUNNEL_DNS_SUFFIXES):
                ips = _doh_lookup_ipv4(host_low)
                if ips:
                    sock_type = type or socket.SOCK_STREAM
                    sock_proto = proto or socket.IPPROTO_TCP
                    if isinstance(port, int):
                        port_num = port
                    elif isinstance(port, str) and port.isdigit():
                        port_num = int(port)
                    elif str(port).lower() == "http":
                        port_num = 80
                    else:
                        port_num = 443
                    return [
                        (socket.AF_INET, sock_type, sock_proto, "", (ip, port_num))
                        for ip in ips
                    ]
            raise

    socket.getaddrinfo = _vortex_getaddrinfo  # type: ignore[assignment]


install_trycloudflare_dns_fallback()


def _read_clipboard_posix() -> str:
    """Read clipboard text on macOS (pbpaste) or Linux (Wayland/X11) with a tkinter fallback."""
    commands: list[list[str]] = []
    if sys.platform == "darwin" and shutil.which("pbpaste"):
        commands.append(["pbpaste"])
    if shutil.which("wl-paste"):
        if os.environ.get("WAYLAND_DISPLAY"):
            commands.insert(0, ["wl-paste", "--no-newline"])
        else:
            commands.append(["wl-paste", "--no-newline"])
    if shutil.which("xclip"):
        commands.append(["xclip", "-selection", "clipboard", "-o"])
    if shutil.which("xsel"):
        commands.append(["xsel", "-ob"])

    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=1.0,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
        except (OSError, subprocess.SubprocessError):
            continue

    # tkinter works on Windows, macOS and X11 (also under XWayland) when available.
    try:
        import tkinter as tk

        root = tk.Tk()
        try:
            root.withdraw()
            return str(root.clipboard_get() or "")
        finally:
            root.destroy()
    except Exception:
        pass
    return ""


def read_windows_clipboard() -> str:
    """Reads text from the system clipboard on Windows, macOS and Linux."""
    if sys.platform != "win32":
        return _read_clipboard_posix()
    try:
        CF_UNICODETEXT = 13
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_bool
        user32.GetClipboardData.argtypes = [ctypes.c_uint]
        user32.GetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = ctypes.c_bool
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_bool

        if not user32.OpenClipboard(None):
            return ""
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr) or ""
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:
        return ""


def load_saved_colab_url() -> tuple[str, str]:
    """Loads the most recently saved Colab tunnel URL and model name from `.vortex_memory/colab_url.json`."""
    saved_model = "auto"
    try:
        if COLAB_STATE_FILE.exists():
            data = json.loads(COLAB_STATE_FILE.read_text(encoding="utf-8"))
            url = (data.get("colab_tunnel_url") or "").strip().rstrip("/")
            model = (data.get("model_name") or "").strip()
            if model:
                saved_model = model
            if url:
                return url, saved_model
    except Exception:
        pass
    return DEFAULT_ACTIVE_TUNNEL, saved_model


def resolve_colab_model_name(
    base_url: str,
    preferred_model: str | None = None,
    timeout: float = 4.0,
) -> str:
    """Resolve the active Ollama model tag on Colab `/api/tags` matching `preferred_model`."""
    base = (base_url or "").strip().rstrip("/")
    pref = (preferred_model or "").strip()
    if not base:
        return pref or "huihui-coder:latest"
    try:
        resp = requests.get(f"{base}/api/tags", timeout=timeout)
        if resp.status_code == 200:
            models = [m.get("name", "").strip() for m in resp.json().get("models", []) if m.get("name")]
            if models:
                if pref:
                    pref_low = pref.lower()
                    pref_base = pref_low.split(":", 1)[0]
                    for m in models:
                        if m.lower() == pref_low:
                            return m
                    for m in models:
                        if m.lower().split(":", 1)[0] == pref_base:
                            return m
                    for m in models:
                        if pref_base in m.lower():
                            return m
                for candidate_hint in ("huihui-coder", "coder", "huihui-qwen", "qwen"):
                    for m in models:
                        if candidate_hint in m.lower():
                            return m
                return models[0]
    except Exception:
        pass
    return pref or "huihui-coder:latest"


def _is_model_loaded_in_ps(ps_models: list[dict], target_model: str) -> str | None:
    """Return matching loaded model name from `/api/ps` payload if present."""
    target_low = (target_model or "").strip().lower()
    target_base = target_low.split(":", 1)[0]
    for entry in ps_models:
        name = (entry.get("name") or entry.get("model") or "").strip()
        if not name:
            continue
        name_low = name.lower()
        name_base = name_low.split(":", 1)[0]
        if not target_low or name_low == target_low or name_base == target_base:
            return name
    return None


def ensure_colab_warmed(
    tunnel_url: str,
    model_name: str | None = None,
    timeout: int = 160,
    num_ctx: int = 4096,
    upgrade_ctx: bool = False,
    status_cb=None,
) -> tuple[bool, str, str]:
    """Ensure the Colab Ollama model is loaded in GPU VRAM before `/api/chat`.

    Returns `(ready, resolved_model, status_code)` where `status_code` is one of:
    `already_warm`, `warmed`, `warmed_after_poll`, `unreachable`, `load_failed`.
    """
    import time as _time

    base = (tunnel_url or "").strip().rstrip("/")
    if not base:
        return False, (model_name or "huihui-coder:latest").strip(), "unreachable"

    resolved = resolve_colab_model_name(base, model_name, timeout=4.0)

    def _check_ps() -> tuple[bool, list[dict]]:
        try:
            r = requests.get(f"{base}/api/ps", timeout=5)
            if r.status_code == 200:
                return True, r.json().get("models", []) or []
        except Exception:
            pass
        return False, []

    ps_ok, ps_models = _check_ps()
    if ps_ok:
        loaded = _is_model_loaded_in_ps(ps_models, resolved)
        if loaded:
            loaded_ctx = 0
            for entry in ps_models:
                if (entry.get("name") or entry.get("model") or "").strip().lower() == loaded.lower():
                    loaded_ctx = int(entry.get("context_length") or 0)
                    break
            if not upgrade_ctx or loaded_ctx >= num_ctx or loaded_ctx == 0:
                return True, loaded, "already_warm"
    else:
        if not is_tunnel_alive(base):
            return False, resolved, "unreachable"

    if status_cb:
        try:
            status_cb(f"⏳ Однократный прогрев GPU нового Colab ({resolved} → VRAM)...")
        except Exception:
            pass

    deadline = _time.time() + max(30, int(timeout))
    # Send an empty `/api/generate` load request (`keep_alive: -1`) — idempotent, does not generate tokens.
    # Keep read timeout <= 115s so if Cloudflare hits 524 (~100s), we poll `/api/ps` instead of stacking requests.
    gen_payload: dict = {"model": resolved, "keep_alive": -1}
    if num_ctx and num_ctx >= 2048:
        gen_payload["options"] = {"num_ctx": int(num_ctx)}
    try:
        gen_timeout = (6, min(115, max(30, int(timeout))))
        resp = requests.post(
            f"{base}/api/generate",
            json=gen_payload,
            timeout=gen_timeout,
        )
        if resp.status_code == 200:
            ps_ok2, ps_models2 = _check_ps()
            loaded2 = _is_model_loaded_in_ps(ps_models2, resolved) if ps_ok2 else None
            return True, (loaded2 or resolved), "warmed"
        if resp.status_code not in (524, 502, 504):
            ps_ok2, ps_models2 = _check_ps()
            loaded2 = _is_model_loaded_in_ps(ps_models2, resolved) if ps_ok2 else None
            if loaded2:
                return True, loaded2, "warmed"
    except Exception:
        pass

    # If `/api/generate` timed out / hit Cloudflare 524, Ollama continues loading weights on Colab.
    # Poll `/api/ps` cleanly without queuing duplicate requests.
    retry_generate_sent = False
    while _time.time() < deadline:
        _time.sleep(2.5)
        ps_ok3, ps_models3 = _check_ps()
        if ps_ok3:
            loaded3 = _is_model_loaded_in_ps(ps_models3, resolved)
            if loaded3:
                return True, loaded3, "warmed_after_poll"
            if not retry_generate_sent and (deadline - _time.time()) > 20:
                retry_generate_sent = True
                try:
                    r2 = requests.post(
                        f"{base}/api/generate",
                        json=gen_payload,
                        timeout=(6, 95),
                    )
                    if r2.status_code == 200:
                        return True, resolved, "warmed"
                except Exception:
                    pass
        elif not is_tunnel_alive(base):
            return False, resolved, "unreachable"

    return False, resolved, "load_failed"


def discover_and_prepare_colab(
    current_failed_url: str | None = None,
    preferred_model: str | None = None,
    warmup: bool = True,
    num_ctx: int = 4096,
    status_cb=None,
) -> tuple[str | None, str, str]:
    """Find an active Colab tunnel, resolve the best matching model tag, save state, and optionally warm VRAM."""
    found = auto_discover_colab_tunnel(current_failed_url=current_failed_url)
    if not found:
        return None, (preferred_model or "huihui-coder:latest"), "not_found"
    resolved_model = resolve_colab_model_name(found, preferred_model)
    save_colab_url(found, resolved_model)
    try:
        requests.post(
            "http://127.0.0.1:8765/api/colab/register",
            json={"tunnel_url": found, "model_name": resolved_model, "backend": "colab-gpu"},
            timeout=1.5,
        )
    except Exception:
        pass
    if not warmup:
        return found, resolved_model, "discovered"
    ready, final_model, status = ensure_colab_warmed(
        found, resolved_model, num_ctx=num_ctx, status_cb=status_cb
    )
    if final_model and final_model != resolved_model:
        save_colab_url(found, final_model)
    return found, (final_model or resolved_model), (status if ready else "load_failed")


def save_colab_url(tunnel_url: str, model_name: str = "huihui-qwen:latest") -> None:
    """Saves the active Colab tunnel URL to `.vortex_memory/colab_url.json` and updates config YAMLs."""
    clean_url = tunnel_url.strip().rstrip("/")
    if not clean_url:
        return
    try:
        COLAB_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        COLAB_STATE_FILE.write_text(
            json.dumps(
                {
                    "colab_tunnel_url": clean_url,
                    "model_name": model_name,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass

    # Also update config YAML files so restarts pick it up
    for cfg_name in ("default.yaml", "cybersec_enigma.yaml", "coder.yaml"):
        cfg_p = CONFIG_DIR / cfg_name
        if cfg_p.exists():
            try:
                txt = cfg_p.read_text(encoding="utf-8")
                new_txt = re.sub(
                    r"(colab_url:\s*)https://[^\s\r\n]+",
                    rf"\g<1>{clean_url}",
                    txt,
                )
                if new_txt != txt:
                    cfg_p.write_text(new_txt, encoding="utf-8")
            except Exception:
                pass


def is_tunnel_alive(url: str, timeout: float = 5.0) -> bool:
    """Checks if a Colab tunnel URL is reachable and responding."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    clean = url.strip().rstrip("/")
    for attempt in range(2):
        try:
            r = requests.get(
                f"{clean}/api/tags",
                headers={"ngrok-skip-browser-warning": "true"},
                timeout=timeout if attempt == 0 else max(timeout, 6.0),
            )
            return r.status_code < 500
        except Exception:
            if attempt == 0:
                time.sleep(0.25)
    return False


def auto_discover_colab_tunnel(current_failed_url: str | None = None) -> str | None:
    """
    Automatically searches for an active Google Colab tunnel URL across:
    1. Saved `.vortex_memory/colab_url.json`
    2. Local Client Port Server (`http://127.0.0.1:8765/api/colab/status`)
    3. Windows Clipboard (`Ctrl+C` on any text containing `https://*.trycloudflare.com`)
    4. Cloud Auto-Beacon (`https://ntfy.sh/vortexcode_colab_1_nevinnyi/raw?poll=1&since=12h`)
    5. Local Ollama/Connector ports (`http://127.0.0.1:11434`, `http://127.0.0.1:8766`)
    """
    failed_norm = (current_failed_url or "").strip().rstrip("/")
    candidates: list[str] = []

    # 1. Check Windows Clipboard first (fastest if user copied a new URL)
    clip_text = read_windows_clipboard()
    if clip_text:
        for m in TUNNEL_REGEX.finditer(clip_text):
            u = m.group(0).rstrip("/")
            if u not in candidates:
                candidates.append(u)

    # 2. Check saved `.vortex_memory/colab_url.json`
    saved_url, saved_model = load_saved_colab_url()
    if saved_url and saved_url not in candidates:
        candidates.append(saved_url)

    # 3. Check local Client Port server status (`http://127.0.0.1:8765/api/colab/status`)
    try:
        r = requests.get("http://127.0.0.1:8765/api/colab/status", timeout=1.5)
        if r.status_code == 200:
            srv_url = (r.json().get("colab_tunnel_url") or "").strip().rstrip("/")
            if srv_url and srv_url not in candidates:
                candidates.append(srv_url)
    except Exception:
        pass

    # 4. Check Cloud Auto-Beacon (`ntfy.sh`)
    try:
        r = requests.get(f"https://ntfy.sh/{CLOUD_BEACON_TOPIC}/raw?poll=1&since=12h", timeout=2.5)
        if r.status_code == 200 and r.text:
            matches = list(TUNNEL_REGEX.finditer(r.text))
            for m in reversed(matches):
                u = m.group(0).rstrip("/")
                if u not in candidates:
                    candidates.append(u)
    except Exception:
        pass

    # 5. Check local ports in case local forwarding is active
    for local_u in ("http://127.0.0.1:11434", "http://127.0.0.1:8766"):
        if local_u not in candidates:
            candidates.append(local_u)

    # Probe candidates (prioritizing URLs different from `failed_norm` first)
    ordered = [c for c in candidates if c != failed_norm] + ([failed_norm] if failed_norm else [])
    for cand in ordered:
        if cand and is_tunnel_alive(cand):
            resolved_model = resolve_colab_model_name(cand, saved_model)
            save_colab_url(cand, resolved_model)
            try:
                requests.post(
                    "http://127.0.0.1:8765/api/colab/register",
                    json={"tunnel_url": cand, "model_name": resolved_model, "backend": "colab-gpu"},
                    timeout=1.5,
                )
            except Exception:
                pass
            return cand

    return None


@dataclass
class ColabNodeState:
    colab_tunnel_url: str | None = field(default_factory=lambda: load_saved_colab_url()[0])
    model_name: str = field(default_factory=lambda: load_saved_colab_url()[1])
    backend_engine: str = "colab-huihui-27b"
    connected: bool = True
    last_heartbeat: float = 0.0
    total_requests: int = 0
    last_error: str | None = None


@dataclass
class PendingLLMJob:
    job_id: str
    payload: dict[str, Any]
    created_at: float = field(default_factory=time.time)
    event: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None


class ColabBridgeManager:
    def __init__(self) -> None:
        self.state = ColabNodeState()
        self.pending_jobs: dict[str, PendingLLMJob] = {}
        self._lock = threading.Lock()

    def register_node(self, tunnel_url: str, model_name: str = "huihui-qwen:latest", backend: str = "colab-gpu") -> dict[str, Any]:
        clean_url = tunnel_url.strip().rstrip("/")
        self.state.colab_tunnel_url = clean_url
        self.state.model_name = model_name
        self.state.backend_engine = backend
        self.state.last_heartbeat = time.time()
        self.state.connected = True
        self.state.last_error = None
        save_colab_url(clean_url, model_name)
        return self.get_status()

    def ping_node(self) -> bool:
        if not self.state.colab_tunnel_url:
            found = auto_discover_colab_tunnel()
            if found:
                self.state.colab_tunnel_url = found
        if not self.state.colab_tunnel_url:
            return False
        if is_tunnel_alive(self.state.colab_tunnel_url):
            self.state.connected = True
            self.state.last_heartbeat = time.time()
            self.state.last_error = None
            return True
        # Try auto-discovery if current URL is dead
        found = auto_discover_colab_tunnel(self.state.colab_tunnel_url)
        if found:
            self.state.colab_tunnel_url = found
            self.state.connected = True
            self.state.last_heartbeat = time.time()
            self.state.last_error = None
            return True
        self.state.connected = False
        return False

    def forward_chat_completion(self, payload: dict[str, Any], timeout: int = 90) -> dict[str, Any]:
        self.state.total_requests += 1

        # Reload latest URL from disk in case another process updated it
        latest_url, _ = load_saved_colab_url()
        if latest_url and latest_url != self.state.colab_tunnel_url:
            self.state.colab_tunnel_url = latest_url

        base = (self.state.colab_tunnel_url or "").strip().rstrip("/")
        if base and base.lower() not in ("auto", "free", "pool") and base.startswith(("http://", "https://")):
            for attempt in range(2):
                headers = {
                    "Content-Type": "application/json",
                    "ngrok-skip-browser-warning": "true",
                }
                req_payload = dict(payload)
                if not req_payload.get("model") or req_payload.get("model") in ("default", "auto"):
                    req_payload["model"] = self.state.model_name

                endpoints = [
                    f"{base}/v1/chat/completions",
                    f"{base}/api/chat",
                ]
                for ep in endpoints:
                    try:
                        r = requests.post(ep, json=req_payload, headers=headers, timeout=timeout)
                        if r.status_code == 200:
                            self.state.connected = True
                            self.state.last_heartbeat = time.time()
                            data = r.json()
                            if "message" in data and "choices" not in data:
                                return {
                                    "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
                                    "object": "chat.completion",
                                    "model": self.state.model_name,
                                    "choices": [
                                        {
                                            "index": 0,
                                            "message": data["message"],
                                            "finish_reason": "stop",
                                        }
                                    ],
                                    "usage": {
                                        "prompt_tokens": data.get("prompt_eval_count", 150),
                                        "completion_tokens": data.get("eval_count", 60),
                                    },
                                }
                            return data
                    except Exception as exc:
                        self.state.last_error = str(exc)

                if attempt == 0:
                    discovered = auto_discover_colab_tunnel(self.state.colab_tunnel_url)
                    if discovered:
                        self.state.colab_tunnel_url = discovered
                        base = discovered
                        continue
                break

        # Seamless fallback to Free LLM API Pool (`awesome-free-llm-apis` + `public-apis`)
        try:
            from vortexcode.bridge.free_llm_router import get_free_router

            router = get_free_router()
            msgs = payload.get("messages") or []
            temp = float(payload.get("temperature", 0.15))
            max_tok = int(payload.get("max_tokens", 4096))
            pref_m = payload.get("model")
            if pref_m in (None, "", "default", "auto", "huihui-coder:latest", "huihui-qwen:latest"):
                pref_m = None
            res = router.chat_completion(
                msgs,
                temperature=temp,
                max_tokens=max_tok,
                preferred_model=pref_m,
                stream=False,
            )
            self.state.connected = True
            self.state.last_heartbeat = time.time()
            self.state.model_name = res["node_id"]
            self.state.backend_engine = f"free-pool:{res['provider']}"
            return {
                "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
                "object": "chat.completion",
                "model": res["model"],
                "provider": res["provider"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": res["content"]},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": res.get("prompt_tokens", 0),
                    "completion_tokens": res.get("completion_tokens", 0),
                },
            }
        except Exception as exc:
            self.state.last_error = str(exc)
            return {
                "_vortex_offline_fallback": True,
                "error": f"Free LLM API Pool error: {exc}",
            }

    def poll_next_job(self) -> dict[str, Any] | None:
        self.state.last_heartbeat = time.time()
        self.state.connected = True
        with self._lock:
            for job_id, job in self.pending_jobs.items():
                if not job.event.is_set() and job.result is None:
                    return {"job_id": job_id, "payload": job.payload}
        return None

    def complete_job(self, job_id: str, result: dict[str, Any]) -> bool:
        self.state.last_heartbeat = time.time()
        with self._lock:
            job = self.pending_jobs.get(job_id)
            if not job:
                return False
            job.result = result
            job.event.set()
            self.pending_jobs.pop(job_id, None)
            return True

    def get_status(self) -> dict[str, Any]:
        return {
            "connected": self.state.connected,
            "colab_tunnel_url": self.state.colab_tunnel_url,
            "model_name": self.state.model_name,
            "backend_engine": self.state.backend_engine,
            "last_heartbeat": self.state.last_heartbeat,
            "total_requests": self.state.total_requests,
            "last_error": self.state.last_error,
            "pending_reverse_jobs": len(self.pending_jobs),
        }
