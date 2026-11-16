"""
Standalone Google Colab / Remote GPU Worker for VortexCode.

Can operate in two modes:
1. Server + Tunnel Mode: Exposes `/v1/chat/completions` (via local Ollama/vLLM/Transformers) over Cloudflared/Ngrok.
2. Reverse Client-Port Polling Mode: Connects to your VortexCode Client Port (`--client-port-url`),
   polls `/api/colab/poll_job`, executes the LLM prompt on the Colab GPU, and posts the result back to
   `/api/colab/submit_job_result`!
"""

from __future__ import annotations

import argparse
import re
import subprocess
import threading
import time
from typing import Any

import requests


def query_local_ollama(payload: dict[str, Any], ollama_base: str = "http://127.0.0.1:11434") -> dict[str, Any]:
    r = requests.post(f"{ollama_base.rstrip('/')}/v1/chat/completions", json=payload, timeout=120)
    r.raise_for_status()
    return r.json()


def run_reverse_poller(client_port_url: str, ollama_base: str, model_name: str) -> None:
    base = client_port_url.rstrip("/")
    print(f"[VortexCode Colab Worker] Reverse polling Client Port at {base} (model={model_name})...")
    while True:
        try:
            resp = requests.get(f"{base}/api/colab/poll_job", timeout=10)
            if resp.status_code == 200:
                job = resp.json().get("job")
                if job:
                    job_id = job["job_id"]
                    payload = job["payload"]
                    payload["model"] = model_name
                    print(f"[VortexCode Colab Worker] Executing LLM job {job_id}...")
                    result = query_local_ollama(payload, ollama_base=ollama_base)
                    requests.post(
                        f"{base}/api/colab/submit_job_result",
                        json={"job_id": job_id, "result": result},
                        timeout=15,
                    )
                    print(f"[VortexCode Colab Worker] Completed job {job_id}!")
        except Exception as exc:
            print(f"[VortexCode Colab Worker] Poll warning: {exc}")
        time.sleep(1.0)


def start_cloudflared_tunnel(local_port: int = 11434, auto_register_url: str | None = None, model_name: str = "qwen2.5-coder:7b") -> str | None:
    """Starts a free Cloudflare Quick Tunnel (`trycloudflare.com`) pointing to local Ollama/vLLM port."""
    proc = subprocess.Popen(
        ["cloudflared", "tunnel", "--url", f"http://127.0.0.1:{local_port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    tunnel_url: str | None = None
    pat = re.compile(r"https://[a-zA-Z0-9\-]+\.trycloudflare\.com")
    assert proc.stdout is not None
    for line in iter(proc.stdout.readline, ""):
        m = pat.search(line)
        if m:
            tunnel_url = m.group(0)
            print("\n" + "=" * 72)
            print(f"🚀 VORTEXCODE GOOGLE COLAB GPU TUNNEL READY: {tunnel_url}")
            print(f"👉 Paste this URL into VortexCode Web UI (http://127.0.0.1:8765) or run:")
            print(f"   python -m vortexcode --colab-url {tunnel_url}")
            print("=" * 72 + "\n")
            if auto_register_url:
                try:
                    requests.post(
                        f"{auto_register_url.rstrip('/')}/api/colab/register",
                        json={"tunnel_url": tunnel_url, "model_name": model_name, "backend": "colab-ollama"},
                        timeout=10,
                    )
                    print(f"✅ Registered tunnel with Client Port: {auto_register_url}")
                except Exception as exc:
                    print(f"⚠️ Auto-register note: {exc}")
            break
    return tunnel_url


def main() -> None:
    parser = argparse.ArgumentParser(description="VortexCode Google Colab GPU Worker")
    parser.add_argument("--model", default="qwen2.5-coder:7b", help="Ollama/vLLM model name")
    parser.add_argument("--ollama-port", type=int, default=11434, help="Local Ollama port")
    parser.add_argument("--client-port-url", default=None, help="Optional VortexCode Client Port URL to register/poll")
    parser.add_argument("--reverse-poll", action="store_true", help="Use reverse job polling instead of tunnel")
    args = parser.parse_args()

    ollama_base = f"http://127.0.0.1:{args.ollama_port}"
    if args.reverse_poll and args.client_port_url:
        run_reverse_poller(args.client_port_url, ollama_base, args.model)
    else:
        t = threading.Thread(
            target=start_cloudflared_tunnel,
            args=(args.ollama_port, args.client_port_url, args.model),
            daemon=True,
        )
        t.start()
        while True:
            time.sleep(10)


if __name__ == "__main__":
    main()
