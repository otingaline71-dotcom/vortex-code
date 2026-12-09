"""Verification helpers for DOCS-mode deliverables (reports, tables, exports)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

OUTPUT_EXTENSIONS = (
    ".txt",
    ".csv",
    ".tsv",
    ".xlsx",
    ".xls",
    ".docx",
    ".md",
    ".json",
    ".pdf",
)
_TEXT_EXTENSIONS = {".txt", ".csv", ".tsv", ".md", ".json", ".log", ".yaml", ".yml"}
_EXT_ALT = "|".join(ext.lstrip(".") for ext in OUTPUT_EXTENSIONS)
_QUOTED_RE = re.compile(
    rf"[`\"']([^`\"']+\.(?:{_EXT_ALT}))[`\"']",
    re.IGNORECASE,
)
_PLAIN_RE = re.compile(
    rf"(?<![\w/.-])([A-Za-z0-9_./\\\-\u0400-\u04FF]+\.(?:{_EXT_ALT}))",
    re.IGNORECASE,
)


@dataclass
class OutputCheck:
    path: Path
    exists: bool
    ok: bool
    size: int = 0
    lines: int = 0
    message: str = ""
    preview: str = ""

    def summary(self) -> str:
        status = "OK" if self.ok else "FAIL"
        base = f"Файл: {self.path} | размер: {self.size} байт | строк: {self.lines} | проверка: {status}"
        if self.message:
            base += f" | {self.message}"
        return base


def is_docs_mode(mode: str | None) -> bool:
    return (mode or "").strip().lower().replace("_", "-") in (
        "docs",
        "doc",
        "document",
        "documents",
    )


def verify_output(path: Path, *, min_bytes: int = 1) -> OutputCheck:
    target = Path(path).expanduser()
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    if not resolved.is_file():
        return OutputCheck(resolved, False, False, message="файл не найден")
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return OutputCheck(resolved, False, False, message=f"stat error: {exc}")
    if size < min_bytes:
        return OutputCheck(resolved, True, False, size=size, message="файл пустой")
    lines = 0
    preview = ""
    if resolved.suffix.lower() in _TEXT_EXTENSIONS:
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return OutputCheck(resolved, True, False, size=size, message=f"read error: {exc}")
        lines = len(text.splitlines())
        preview = "\n".join(text.splitlines()[:6])
        if lines == 0:
            return OutputCheck(resolved, True, False, size=size, lines=0, message="0 строк")
    return OutputCheck(resolved, True, True, size=size, lines=lines, preview=preview)


def _desktop_roots() -> list[Path]:
    roots = [Path.home() / "Desktop", Path.home() / "Рабочий стол"]
    user_dirs = Path.home() / ".config" / "user-dirs.dirs"
    try:
        if user_dirs.is_file():
            for line in user_dirs.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().startswith("XDG_DESKTOP_DIR="):
                    raw = line.split("=", 1)[1].strip().strip('"')
                    raw = raw.replace("$HOME", str(Path.home()))
                    roots.append(Path(raw).expanduser())
    except OSError:
        pass
    return roots


def extract_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    for match in _QUOTED_RE.finditer(text or ""):
        candidates.append(match.group(1).strip())
    for match in _PLAIN_RE.finditer(text or ""):
        candidates.append(match.group(1).strip())
    seen: set[str] = set()
    unique: list[str] = []
    for candidate in candidates:
        key = candidate.strip().strip(".,;:)")
        if key and key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def resolve_candidates(candidates: list[str], workspace: Path) -> list[Path]:
    roots: list[Path] = [workspace, Path.cwd(), *_desktop_roots()]
    seen: set[str] = set()
    resolved: list[Path] = []
    for candidate in candidates:
        raw = Path(candidate).expanduser()
        options: list[Path] = []
        if raw.is_absolute():
            options.append(raw)
        else:
            options.append(Path.cwd() / raw)
            for root in roots:
                options.append(root / raw)
                if raw.name and raw.name != str(raw):
                    options.append(root / raw.name)
        picked: Path | None = None
        for option in options:
            if option.is_file():
                picked = option
                break
        if picked is None:
            picked = options[0] if options else raw
        try:
            key = str(picked.resolve())
        except OSError:
            key = str(picked)
        if key not in seen:
            seen.add(key)
            resolved.append(picked)
    return resolved


def verify_docs_submission(
    payload: str, workspace: Path
) -> tuple[bool, list[OutputCheck], str]:
    """Validate that a DOCS-mode ``submit`` points at a real, non-empty output file."""

    candidates = extract_candidates(payload)
    if not candidates:
        return (
            False,
            [],
            (
                "❌ DOCS: задача требует реального файла, но он не создан.\n"
                "НЕ отвечай, что инструменты недоступны — они есть. Вызови инструмент в ``` блоке:\n"
                'make_docx "<путь.docx>"\\n<markdown>\\nend_of_docx  (Word)\n'
                'make_xlsx "<путь.xlsx>"\\n## Лист\\n| ... |\\nend_of_xlsx  (Excel)\n'
                'make_pptx "<путь.pptx>"\\n## Слайд\\n- пункт\\nend_of_pptx  (PowerPoint)\n'
                'make_csv "<путь.csv>"\\n| ... |\\nend_of_csv  (CSV)\n'
                'make_pdf "<путь.pdf>"\\n<markdown>\\nend_of_pdf  (PDF)\n'
                "Затем в `submit` укажи путь и размер: `submit Готово: <путь> | N байт | проверено`."
            ),
        )

    checks = [verify_output(path) for path in resolve_candidates(candidates, workspace)]
    valid = [check for check in checks if check.ok]
    if valid:
        report = "\n".join(check.summary() for check in valid)
        return True, checks, report

    missing = "\n".join(check.summary() for check in checks)
    return (
        False,
        checks,
        (
            "❌ DOCS: целевой файл не создан или пуст. `submit` заблокирован.\n"
            f"{missing}\n"
            "Вызови `make_docx` / `make_xlsx` / `make_pptx` / `make_csv` / `make_pdf` "
            "(или `write_file` для текста), создай РЕАЛЬНЫЙ файл, проверь `verify_output \"<path>\"` "
            "и укажи путь в `submit`. Не утверждай, что инструментов нет — они доступны."
        ),
    )
