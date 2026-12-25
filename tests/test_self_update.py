"""Tests for real GitHub/upstream self-update check and pull."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return (proc.stdout or "").strip()


def _configure(repo: Path) -> None:
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")


def test_self_update_detects_and_pulls_new_github_commit(tmp_path, monkeypatch):
    from vortexcode.tools.self_update import (
        check_for_updates,
        format_update_report,
        run_self_update,
    )

    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _configure(origin)
    (origin / "pyproject.toml").write_text('version = "1.0.0"\n', encoding="utf-8")
    (origin / "main.py").write_text("print('v1')\n", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "initial")
    _git(origin, "branch", "-M", "main")

    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(origin), str(remote))

    local = tmp_path / "local"
    _git(tmp_path, "clone", "-q", str(remote), str(local))
    _configure(local)
    # Publish a new commit through a separate clone so the local checkout is behind.
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(remote), str(other))
    _configure(other)
    (other / "pyproject.toml").write_text('version = "1.1.0"\n', encoding="utf-8")
    (other / "main.py").write_text("print('v2')\n", encoding="utf-8")
    _git(other, "add", ".")
    _git(other, "commit", "-q", "-m", "feat: upstream update")
    _git(other, "push", "-q", "origin", "main")

    report = check_for_updates(local)
    assert report.ok
    assert report.behind == 1
    assert report.update_available is True
    assert report.remote_url == str(remote)
    assert report.remote_commit
    assert "upstream update" in report.latest_subject or report.latest_subject
    text = format_update_report(report)
    assert "Доступно обновлений" in text
    assert "feat: upstream update" in text

    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    applied = run_self_update(None, local, reinstall=False)
    assert applied.ok, applied
    assert applied.behind == 1
    assert (local / "pyproject.toml").read_text(encoding="utf-8").strip() == 'version = "1.1.0"'
    assert "v2" in (local / "main.py").read_text(encoding="utf-8")

    after = check_for_updates(local)
    assert after.behind == 0
    assert after.update_available is False
    assert "актуальную версию" in format_update_report(after)


def test_self_update_non_git_directory_is_reported(tmp_path):
    from vortexcode.tools.self_update import check_for_updates

    report = check_for_updates(tmp_path)
    assert report.update_available is False
    assert not report.behind
    assert any("не git-репозиторий" in step.detail for step in report.steps)
