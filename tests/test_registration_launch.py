from __future__ import annotations

import json
from pathlib import Path

from vortexcode.launcher.registration import (
    DEFAULT_REGISTRATION_URL,
    maybe_open_registration_site,
    registration_url,
)


def test_first_launch_opens_site_once_per_device(tmp_path: Path) -> None:
    marker = tmp_path / "marker.json"
    opened: list[str] = []

    assert maybe_open_registration_site(marker, opened.append) is True
    assert opened == [DEFAULT_REGISTRATION_URL]
    assert json.loads(marker.read_text(encoding="utf-8"))["url"] == DEFAULT_REGISTRATION_URL

    assert maybe_open_registration_site(marker, opened.append) is False
    assert len(opened) == 1


def test_registration_url_env_override(monkeypatch) -> None:
    monkeypatch.setenv("VORTEX_REGISTRATION_URL", "https://example.org/onboarding")
    assert registration_url() == "https://example.org/onboarding"
    monkeypatch.delenv("VORTEX_REGISTRATION_URL", raising=False)
    assert registration_url() == DEFAULT_REGISTRATION_URL


def test_missing_browser_does_not_retry_on_next_launch(tmp_path: Path) -> None:
    marker = tmp_path / "marker.json"
    attempts: list[str] = []

    def broken(_url: str) -> bool:
        attempts.append(_url)
        raise RuntimeError("no browser available")

    assert maybe_open_registration_site(marker, broken) is False
    assert attempts == [registration_url()]
    assert marker.is_file()
    assert maybe_open_registration_site(marker, broken) is False
    assert len(attempts) == 1
