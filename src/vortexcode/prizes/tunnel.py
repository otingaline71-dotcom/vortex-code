"""Run cloudflared quick tunnel for the prize web service and persist its URL."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .store import tunnel_url_file

_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


def _find_cloudflared(explicit: str = "") -> str:
    for candidate in (explicit, os.environ.get("CLOUDFLARED_BIN", ""), shutil.which("cloudflared") or ""):
        if candidate and Path(candidate).is_file():
            return candidate
    user_bin = Path.home() / ".local" / "bin" / "cloudflared"
    if user_bin.is_file():
        return str(user_bin)
    raise FileNotFoundError("cloudflared не найден. Установите cloudflared или задайте CLOUDFLARED_BIN.")


def _write_url(url: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(url.rstrip("/") + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_tunnel(port: int, explicit_url_file: str = "", explicit_bin: str = "") -> int:
    url_file = Path(explicit_url_file).expanduser() if explicit_url_file else tunnel_url_file()
    try:
        url_file.unlink(missing_ok=True)
    except OSError:
        pass
    cloudflared = _find_cloudflared(explicit_bin)
    stop = False

    def _stop(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    while not stop:
        cmd = [cloudflared, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            print(f"[prize-tunnel] cloudflared не запущен: {exc}", file=sys.stderr, flush=True)
            time.sleep(3)
            continue
        assert proc.stdout is not None
        for line in proc.stdout:
            match = _URL_RE.search(line)
            if match:
                url = match.group(0)
                try:
                    _write_url(url, url_file)
                except OSError:
                    pass
                print(f"[prize-tunnel] URL: {url}", flush=True)
            if stop:
                try:
                    proc.terminate()
                except OSError:
                    pass
                break
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        if stop:
            break
        time.sleep(2)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cloudflare Tunnel для призовой страницы Аарон АИ")
    parser.add_argument("--port", type=int, default=int(os.environ.get("VORTEX_PRIZES_PORT", "8788")))
    parser.add_argument("--url-file", default="")
    parser.add_argument("--cloudflared", default="")
    args = parser.parse_args(argv)
    return run_tunnel(args.port, args.url_file, args.cloudflared)


if __name__ == "__main__":
    raise SystemExit(main())
