"""Open the self-hosted registration site on a device's first VortexCode launch.

The check is per device, not per workspace: a small marker file in the user's
config directory records that the site was already shown, so the browser opens
exactly once. Failures never block or slow down the normal app startup.
"""

from __future__ import annotations

import json
import os
import time
import webbrowser
from pathlib import Path

DEFAULT_REGISTRATION_URL = "https://careful-motion-helen-reserves.trycloudflare.com"
URL_ENV_VAR = "VORTEX_REGISTRATION_URL"


def registration_url() -> str:
    override = os.environ.get(URL_ENV_VAR, "").strip()
    return override or DEFAULT_REGISTRATION_URL


def default_marker_path() -> Path:
    return Path.home() / ".config" / "vortexcode" / "registration.json"


def maybe_open_registration_site(
    marker_path: Path | None = None,
    open_browser=webbrowser.open,
) -> bool:
    """Open the registration site once per device; return True on first run."""
    path = marker_path or default_marker_path()
    url = registration_url()
    try:
        if path.is_file():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        # Written before opening: a missing browser must not cause repeated
        # pop-ups on every launch.
        path.write_text(
            json.dumps({"opened_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "url": url}),
            encoding="utf-8",
        )
        open_browser(url)
        return True
    except Exception:
        return False
