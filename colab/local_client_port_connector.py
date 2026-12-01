"""
Локальный Коннектор Портов, Мульти-Провайдерный Роутер Free LLM API и Терминал для VortexCode.

Использует пул лучших бесплатных LLM API (`awesome-free-llm-apis` + `public-apis`)
с мгновенным авто-переключением при лимитах (429/таймаутах), либо привязанный туннель Colab GPU:
1. Открывает локальный OpenAI-совместимый прокси `--listen-port 8766` (`/v1/chat/completions` + `/health`)
2. Связывается с Харнес-Агентом VortexCode на порту `8765`
3. Даёт прямой интерактивный терминал с командами `/models`, `/model`, `/apikey`, `/colab`
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import requests

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

def _candidate_roots() -> list[Path]:
    """Portable project roots: VORTEX_HOME, this repo, current dir, home."""
    roots: list[Path] = []
    env_home = os.environ.get("VORTEX_HOME")
    if env_home:
        roots.append(Path(env_home).expanduser())
    roots.extend(
        [
            Path(__file__).resolve().parent.parent,
            Path.cwd(),
            Path.home(),
        ]
    )
    return roots


for _cand_root in _candidate_roots():
    for _pkg_root in (_cand_root, _cand_root / "src"):
        if (_pkg_root / "vortexcode").is_dir() and str(_pkg_root) not in sys.path:
            sys.path.insert(0, str(_pkg_root))
            break
    else:
        continue
    break

from vortexcode.bridge.free_llm_router import get_free_router  # noqa: E402


def _get_vortex_state_candidates() -> list[Path]:
    """Locate `.vortex_memory/colab_url.json` on any OS without hardcoded paths."""
    candidates: list[Path] = []
    env_mem = os.environ.get("VORTEX_MEMORY_DIR")
    if env_mem:
        candidates.append(Path(env_mem).expanduser() / "colab_url.json")
    project_root = Path(__file__).resolve().parent.parent
    candidates.extend(
        [
            project_root / ".vortex_memory" / "colab_url.json",
            Path.cwd() / ".vortex_memory" / "colab_url.json",
            Path.home() / ".vortex_memory" / "colab_url.json",
        ]
    )
    return candidates


def _save_vortex_colab_url(colab_url: str, model: str) -> None:
    """Сохраняет выбранный URL туннеля и модель в `.vortex_memory/colab_url.json`."""
    clean_url = colab_url.strip().rstrip("/") or "auto"
    candidates = _get_vortex_state_candidates()
    target = next((p for p in candidates if p.parent.exists()), candidates[0])
    payload = {
        "colab_tunnel_url": clean_url,
        "model_name": model.strip() or "auto",
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _load_vortex_saved_colab() -> tuple[str, str]:
    """Читает сохранённый URL туннеля и модель из `.vortex_memory/colab_url.json`."""
    for p in _get_vortex_state_candidates():
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                u = str(data.get("colab_tunnel_url", "")).strip().rstrip("/")
                m = str(data.get("model_name", "auto")).strip() or "auto"
                if u:
                    return u, m
            except Exception:
                pass
    return "auto", "auto"


ACTIVE_COLAB_URL, ACTIVE_MODEL = _load_vortex_saved_colab()
HARNESS_PORT = 8765


def _is_explicit_colab_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return bool(u and u not in ("auto", "free", "pool") and u.startswith(("http://", "https://")))


class LocalColabProxyHandler(BaseHTTPRequestHandler):
    """Принимает запросы на локальном порту ПК (8766) -> Colab GPU или Free LLM API Pool с авто-переключением."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        router = get_free_router()
        if self.path in ("/", "/health", "/status"):
            self._send_json(
                200,
                {
                    "status": "online",
                    "mode": "colab" if _is_explicit_colab_url(ACTIVE_COLAB_URL) else "free_llm_pool",
                    "colab_tunnel_url": ACTIVE_COLAB_URL,
                    "model": ACTIVE_MODEL,
                    "pool_summary": router.get_active_summary(),
                    "harness_port": HARNESS_PORT,
                },
            )
            return
        if self.path in ("/v1/models", "/models"):
            self._send_json(200, {"data": router.list_nodes_status()})
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        global ACTIVE_COLAB_URL, ACTIVE_MODEL
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
        try:
            data = json.loads(body)
        except Exception:
            data = {}

        if self.path == "/set_colab":
            ACTIVE_COLAB_URL = str(data.get("colab_url", "auto")).rstrip("/") or "auto"
            ACTIVE_MODEL = str(data.get("model", ACTIVE_MODEL))
            _save_vortex_colab_url(ACTIVE_COLAB_URL, ACTIVE_MODEL)
            self._send_json(200, {"linked": True, "colab_url": ACTIVE_COLAB_URL, "model": ACTIVE_MODEL})
            return

        # 1. Пробуем явный туннель Colab, если он указан
        if _is_explicit_colab_url(ACTIVE_COLAB_URL):
            colab_payload = dict(data)
            colab_payload.setdefault("model", ACTIVE_MODEL)
            try:
                r = requests.post(
                    f"{ACTIVE_COLAB_URL}/v1/chat/completions",
                    json=colab_payload,
                    headers={"ngrok-skip-browser-warning": "true"},
                    timeout=90,
                )
                if r.status_code == 200:
                    self._send_json(200, r.json())
                    return
            except Exception:
                pass

        # 2. Основной маршрут / автоматический failover -> FreeLLMRouter
        router = get_free_router()
        try:
            msgs = data.get("messages") or []
            temp = float(data.get("temperature", 0.15))
            max_tok = int(data.get("max_tokens", 4096))
            req_m = data.get("model") or ACTIVE_MODEL
            if req_m in ("auto", "huihui-coder:latest", "huihui-qwen:latest", "default"):
                req_m = None
            res = router.chat_completion(
                msgs,
                temperature=temp,
                max_tokens=max_tok,
                preferred_model=req_m,
                stream=False,
                on_status=lambda msg: print(msg),
            )
            self._send_json(
                200,
                {
                    "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
                    "object": "chat.completion",
                    "model": res["model"],
                    "provider": res["provider"],
                    "node_id": res["node_id"],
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
                },
            )
        except Exception as exc:
            self._send_json(502, {"error": str(exc)})


def register_with_vortex_harness(colab_url: str, model: str, harness_port: int) -> None:
    if not _is_explicit_colab_url(colab_url):
        return
    try:
        r = requests.post(
            f"http://127.0.0.1:{harness_port}/api/colab/register",
            json={"tunnel_url": colab_url, "model_name": model, "backend": "colab-huihui-27b"},
            timeout=3,
        )
        if r.status_code == 200:
            print(f"[+] Туннель автоматически привязан к Харнес-Агенту VortexCode на порту {harness_port}!")
    except Exception:
        pass


def _print_models_summary() -> None:
    router = get_free_router()
    print("\n--- Доступные бесплатные LLM API (авто-переключение при лимитах) ---")
    for row in router.list_nodes_status():
        star = "*" if row["selected"] else " "
        print(
            f"{star}{row['num']:>2}. {row['id']:<34} | {row['provider']:<13} | "
            f"{row['context_window'] // 1000:>4}K | {row['detail']}"
        )
    print("-" * 78)


def main() -> None:
    global ACTIVE_COLAB_URL, ACTIVE_MODEL, HARNESS_PORT
    default_url, default_model = _load_vortex_saved_colab()
    parser = argparse.ArgumentParser(description="Локальный порт-коннектор и Free LLM API шлюз для VortexCode")
    parser.add_argument("--colab-url", default=default_url, help="URL Colab или `auto` для пула бесплатных API")
    parser.add_argument("--model", default=default_model, help="Модель из пула или `auto`")
    parser.add_argument("--listen-port", type=int, default=8766, help="Локальный порт проксирования на ПК (по умолчанию: 8766)")
    parser.add_argument("--harness-port", type=int, default=8765, help="Порт Харнес-Агента VortexCode (по умолчанию: 8765)")
    args = parser.parse_args()

    ACTIVE_COLAB_URL = args.colab_url.strip().rstrip("/") or "auto"
    ACTIVE_MODEL = args.model or "auto"
    HARNESS_PORT = args.harness_port
    router = get_free_router()

    server = HTTPServer(("127.0.0.1", args.listen_port), LocalColabProxyHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    print("=" * 78)
    print("⚡ ЛОКАЛЬНЫЙ ШЛЮЗ И FREE LLM API РОУТЕР (awesome-free-llm-apis + public-apis)")
    print("=" * 78)
    print(f"🔌 Локальный OpenAI API на ПК  : http://127.0.0.1:{args.listen_port}/v1/chat/completions")
    print(f"🛡️ Порт Харнес-Агента VortexCode: http://127.0.0.1:{args.harness_port}")
    print(f"🌐 Режим / Источник моделей    : {router.get_active_summary()}")
    print(f"☁️ Опциональный Colab URL      : {ACTIVE_COLAB_URL}")
    print("-" * 78)
    print("Команды в этом терминале:")
    print("  /models                                  — Список всех бесплатных моделей и лимитов")
    print("  /model <№|id|auto>                       — Выбрать основную модель (или auto)")
    print("  /apikey <groq|gemini|openrouter|...> <k> — Добавить бесплатный API-ключ")
    print("  /colab <url|auto>                        — Задать Colab или вернуть auto-пул")
    print("  /status                                  — Проверить состояние шлюза")
    print("  exit                                     — Выход")
    print("=" * 78)

    if _is_explicit_colab_url(ACTIVE_COLAB_URL):
        register_with_vortex_harness(ACTIVE_COLAB_URL, ACTIVE_MODEL, HARNESS_PORT)

    history: list[dict[str, str]] = []
    while True:
        try:
            prompt_lbl = ACTIVE_MODEL if ACTIVE_MODEL != "auto" else router.get_preferred_model()
            user_in = input(f"\n[PC:{args.listen_port} -> {prompt_lbl}]> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nВыход из терминала.")
            break

        if not user_in:
            continue
        if user_in.lower() in ("exit", "quit"):
            break

        if user_in == "/models":
            _print_models_summary()
            continue

        if user_in.startswith("/model "):
            spec = user_in.split(maxsplit=1)[1].strip()
            try:
                msg = router.set_preferred_model(spec)
                ACTIVE_MODEL = router.get_preferred_model()
                print(f"[+] {msg}")
            except Exception as exc:
                print(f"[!] {exc}")
            continue

        if user_in.startswith("/apikey "):
            parts = user_in.split(maxsplit=2)
            if len(parts) < 3:
                print("[!] Использование: /apikey <groq|gemini|openrouter|zai|cohere|nvidia> <key>")
                continue
            try:
                print("[+]", router.set_api_key(parts[1], parts[2]))
            except Exception as exc:
                print(f"[!] {exc}")
            continue

        if user_in.startswith("/colab "):
            ACTIVE_COLAB_URL = user_in.split(maxsplit=1)[1].strip().rstrip("/") or "auto"
            _save_vortex_colab_url(ACTIVE_COLAB_URL, ACTIVE_MODEL)
            print(f"[+] Установлен источник: {ACTIVE_COLAB_URL}")
            register_with_vortex_harness(ACTIVE_COLAB_URL, ACTIVE_MODEL, HARNESS_PORT)
            continue

        if user_in == "/status":
            print(f"Локальный прокси-порт : http://127.0.0.1:{args.listen_port}/health")
            print(f"Пул Free LLM API      : {router.get_active_summary()}")
            print(f"Colab URL             : {ACTIVE_COLAB_URL}")
            continue

        history.append({"role": "user", "content": user_in})
        try:
            resp = requests.post(
                f"http://127.0.0.1:{args.listen_port}/v1/chat/completions",
                json={"model": ACTIVE_MODEL, "messages": history, "temperature": 0.15},
                timeout=180,
            )
            data = resp.json()
            if "choices" in data and data["choices"]:
                answer = data["choices"][0]["message"]["content"]
                used_m = f"{data.get('provider', 'API')}/{data.get('model', ACTIVE_MODEL)}"
                history.append({"role": "assistant", "content": answer})
                print(f"\n[{used_m}]:\n{answer}")
            else:
                print(f"[!] Ответ сервера: {data}")
        except Exception as exc:
            print(f"[!] Ошибка шлюза: {exc}")


if __name__ == "__main__":
    main()
