"""
Self-update support for VortexCode.

Выполняет обновление самого харнеса: ``git pull --ff-only`` из каталога
репозитория (а не из рабочей папки пользователя), переустановку пакета
``pip install -e .`` (обновляет скрипты ``vortex`` / ``vortexcode``) и
перезагрузку встроенных и пользовательских плагинов.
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
    steps: list[UpdateStep] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(step.status != "fail" for step in self.steps)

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
    """Проверить наличие обновлений в upstream без изменения файлов."""
    repo = Path(repo_root or REPO_ROOT).resolve()
    report = UpdateReport(repo_root=repo)
    report.version_before = report.version_after = _read_version(repo) or __version__

    if not (repo / ".git").is_dir():
        report.add("git", "skip", "не git-репозиторий — проверка обновлений недоступна")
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
        report.add("git fetch", "ok", f"upstream {upstream}; доступно новых коммитов: {report.behind}")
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
    """Обновить VortexCode. При ``check_only`` только проверить upstream."""
    repo = Path(repo_root or REPO_ROOT).resolve()
    if check_only:
        return check_for_updates(repo)

    report = UpdateReport(repo_root=repo)
    report.version_before = _read_version(repo) or __version__

    if not (repo / ".git").is_dir():
        report.add("git pull", "skip", "не git-репозиторий — шаг пропущен")
    elif _upstream_ref(repo) is None:
        report.add("git pull", "skip", "upstream не настроен (нет origin/main)")
    else:
        code, out, err = _run(
            ["git", "pull", "--ff-only"],
            repo,
            timeout=120,
            env_extra={"GIT_TERMINAL_PROMPT": "0"},
        )
        if code == 0:
            last_line = out.splitlines()[-1] if out else "уже актуально"
            report.add("git pull", "ok", last_line)
        else:
            report.add("git pull", "fail", err or out or "git pull завершился с ошибкой")

    if reinstall:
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
    lines = [version_line, ""]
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
