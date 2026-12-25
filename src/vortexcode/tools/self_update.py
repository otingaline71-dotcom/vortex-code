"""
Self-update support for VortexCode.

Проверяет удалённый GitHub-репозиторий (``git fetch``), сообщает о найденных
обновлениях и выполняет ``git pull --ff-only`` из каталога репозитория (а не из
рабочей папки пользователя), переустанавливает пакет ``pip install -e .`` и
перезагружает встроенные и пользовательские плагины.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vortexcode import REPO_ROOT, __version__

_STATUS_ICONS = {"ok": "✅", "skip": "ℹ️", "fail": "❌"}
DEFAULT_GITHUB_REPO = "otingaline71-dotcom/vortex-code"


@dataclass
class UpdateStep:
    name: str
    status: str = "ok"
    detail: str = ""


@dataclass
class UpdateReport:
    repo_root: Path = REPO_ROOT
    version_before: str = __version__
    version_after: str = __version__
    behind: int | None = None
    remote_url: str = ""
    branch: str = ""
    local_commit: str = ""
    remote_commit: str = ""
    latest_subject: str = ""
    steps: list[UpdateStep] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(step.status != "fail" for step in self.steps)

    @property
    def update_available(self) -> bool:
        return bool(self.behind and self.behind > 0)

    def add(self, name: str, status: str = "ok", detail: str = "") -> UpdateStep:
        step = UpdateStep(name=name, status=status, detail=detail)
        self.steps.append(step)
        return step


def _run(
    cmd: list[str],
    cwd: Path,
    timeout: int = 300,
    env_extra: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Запустить команду без оболочки; вернуть (код, stdout, stderr)."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env={**os.environ, **env_extra} if env_extra else None,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except FileNotFoundError as exc:
        return 127, "", f"команда не найдена: {exc}"
    except subprocess.TimeoutExpired:
        return 124, "", f"таймаут {timeout}s"
    except Exception as exc:
        return 1, "", str(exc)


def _upstream_ref(repo: Path) -> str | None:
    code, out, _ = _run(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        repo,
        timeout=15,
    )
    if code == 0 and out:
        return out.splitlines()[0].strip()
    return None


def _remote_url(repo: Path) -> str:
    code, out, _ = _run(["git", "remote", "get-url", "origin"], repo, timeout=10)
    if code == 0 and out:
        return out.splitlines()[0].strip()
    return f"https://github.com/{DEFAULT_GITHUB_REPO}.git"


def _rev_parse(repo: Path, ref: str) -> str:
    code, out, _ = _run(["git", "rev-parse", ref], repo, timeout=10)
    return out.splitlines()[0].strip() if code == 0 and out else ""


def _read_version(repo: Path) -> str | None:
    pyproject = repo / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        raw = pyproject.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    match = re.search(r'^\s*version\s*=\s*"([^"]+)"', raw, re.MULTILINE)
    return match.group(1) if match else None


def check_for_updates(repo_root: Path | None = None) -> UpdateReport:
    """Проверить наличие обновлений в upstream на GitHub без изменения файлов."""
    repo = Path(repo_root or REPO_ROOT).resolve()
    report = UpdateReport(repo_root=repo)
    report.version_before = report.version_after = _read_version(repo) or __version__
    report.remote_url = _remote_url(repo)

    if not (repo / ".git").is_dir():
        report.add("git fetch", "skip", "не git-репозиторий — проверка обновлений недоступна")
        return report

    code, out, err = _run(
        ["git", "fetch", "--prune"],
        repo,
        timeout=60,
        env_extra={"GIT_TERMINAL_PROMPT": "0"},
    )
    if code != 0:
        report.add("git fetch", "fail", err or out or "git fetch завершился с ошибкой")
        return report

    upstream = _upstream_ref(repo)
    if upstream is None:
        report.add("git fetch", "skip", "upstream не настроен (нет origin/main)")
        return report
    report.branch = upstream
    report.local_commit = _rev_parse(repo, "HEAD")
    report.remote_commit = _rev_parse(repo, upstream)
    subject_code, subject_out, _ = _run(
        ["git", "log", "-1", "--pretty=%h %s", upstream], repo, timeout=10
    )
    if subject_code == 0:
        report.latest_subject = subject_out.strip()[:200]

    code, out, err = _run(["git", "rev-list", "--count", f"HEAD..{upstream}"], repo, timeout=15)
    if code != 0:
        report.add("git fetch", "fail", err or out or "не удалось сравнить HEAD и upstream")
        return report

    try:
        report.behind = int(out.strip() or "0")
    except ValueError:
        report.behind = None

    if report.behind is None:
        report.add("git fetch", "ok", f"upstream {upstream}; число новых коммитов неизвестно")
    elif report.behind == 0:
        report.add("git fetch", "ok", f"upstream {upstream}; обновлений нет")
    else:
        report.add(
            "git fetch",
            "ok",
            f"upstream {upstream}; доступно новых коммитов: {report.behind}",
        )
    return report


def reload_plugins(env: Any) -> tuple[str, str]:
    """Перезагрузить встроенные модульные и пользовательские плагины."""
    if env is None:
        return "skip", "среда выполнения не передана"
    try:
        if hasattr(env, "apply_plugin_settings"):
            env.apply_plugin_settings(env.plugins_settings)
        root_loaded: list[str] = []
        root_mgr = getattr(env, "root_plugin_manager", None)
        if root_mgr is not None:
            root_loaded = root_mgr.reload()
        builtin_count = len(env.plugin_manager.list_plugins())
        return (
            "ok",
            f"встроенных: {builtin_count}; пользовательских: {len(root_loaded)} "
            f"({', '.join(root_loaded) or 'нет'})",
        )
    except Exception as exc:
        return "fail", f"ошибка перезагрузки плагинов: {exc}"


def run_self_update(
    env: Any = None,
    repo_root: Path | None = None,
    *,
    check_only: bool = False,
    reinstall: bool = True,
) -> UpdateReport:
    """Проверить GitHub и обновить VortexCode. При ``check_only`` только проверить."""
    repo = Path(repo_root or REPO_ROOT).resolve()
    if check_only:
        return check_for_updates(repo)

    report = UpdateReport(repo_root=repo)
    report.version_before = _read_version(repo) or __version__

    check = check_for_updates(repo)
    report.remote_url = check.remote_url
    report.branch = check.branch
    report.local_commit = check.local_commit
    report.remote_commit = check.remote_commit
    report.latest_subject = check.latest_subject
    report.behind = check.behind
    report.steps.extend(check.steps)

    if not (repo / ".git").is_dir() or _upstream_ref(repo) is None:
        report.add("git pull", "skip", "обновление невозможно: нет git upstream")
    elif not check.ok:
        report.add("git pull", "skip", "проверка GitHub не удалась — обновление не применялось")
    elif check.behind == 0:
        report.add("git pull", "skip", "обновлений нет — установлена актуальная версия")
    else:
        code, out, err = _run(
            ["git", "pull", "--ff-only"],
            repo,
            timeout=120,
            env_extra={"GIT_TERMINAL_PROMPT": "0"},
        )
        if code == 0:
            last_line = out.splitlines()[-1] if out else "обновлено"
            report.add("git pull", "ok", last_line)
        else:
            report.add("git pull", "fail", err or out or "git pull завершился с ошибкой")

    if reinstall and report.ok and (report.behind or 0) > 0:
        code, out, err = _run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-build-isolation",
                "--no-deps",
                "-e",
                str(repo),
            ],
            repo,
            timeout=300,
        )
        if code == 0:
            report.add("pip install -e .", "ok", "пакет и скрипты vortex/vortexcode переустановлены")
        else:
            report.add("pip install -e .", "fail", err or out or "pip install завершился с ошибкой")

    # Validate the launcher entrypoints (main.py / VortexCode.py) after update,
    # so a broken pull cannot leave the app unstartable.
    launchers = [p for p in (repo / "main.py", repo / "VortexCode.py") if p.is_file()]
    if launchers:
        bad: list[str] = []
        for lp in launchers:
            code, _out, _err = _run(
                [sys.executable, "-m", "py_compile", str(lp)], repo, timeout=30
            )
            if code != 0:
                bad.append(lp.name)
        if bad:
            report.add("launcher check", "fail", "синтаксис сломан: " + ", ".join(bad))
        else:
            report.add("launcher check", "ok", "main.py компилируется")

    if env is not None:
        status, detail = reload_plugins(env)
        report.add("plugins reload", status, detail)

    report.version_after = _read_version(repo) or report.version_before
    return report


def format_update_report(report: UpdateReport) -> str:
    """Текст отчёта для CLI и интерактивной оболочки."""
    if report.version_before == report.version_after:
        version_line = f"Версия: {report.version_before}"
    else:
        version_line = f"Версия: {report.version_before} → {report.version_after}"
    lines = [version_line]
    if report.remote_url:
        lines.append(f"GitHub: {report.remote_url}")
    if report.local_commit or report.remote_commit:
        local_short = report.local_commit[:10] or "—"
        remote_short = report.remote_commit[:10] or "—"
        commit_line = f"Коммит: {local_short} → {remote_short}"
        if report.latest_subject:
            commit_line += f" · {report.latest_subject}"
        lines.append(commit_line)
    lines.append("")
    for step in report.steps:
        icon = _STATUS_ICONS.get(step.status, "•")
        detail = step.detail or step.status
        if len(detail) > 600:
            detail = "…" + detail[-600:]
        lines.append(f"{icon} {step.name}: {detail}")
    if report.behind is not None:
        lines.append("")
        if report.behind == 0:
            lines.append("Вы используете актуальную версию.")
        else:
            lines.append(f"Доступно обновлений (коммитов): {report.behind}")
    return "\n".join(lines)
