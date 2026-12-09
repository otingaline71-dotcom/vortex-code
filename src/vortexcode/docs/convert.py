"""Office format conversion via LibreOffice (headless) when available.

Covers DOCX<->PDF, legacy Office (DOC/XLS/PPT) -> modern OOXML, ODF, RTF
and text conversions. Falls back to pure-Python paths where possible and
reports a clear error when LibreOffice is required but not installed.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

_SOFFICE_FORMATS: dict[str, list[str]] = {
    "pdf": [".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".odt", ".ods", ".odp", ".rtf", ".txt", ".csv", ".md"],
    "docx": [".pdf", ".odt", ".rtf", ".txt", ".doc", ".md"],
    "xlsx": [".xls", ".ods", ".csv"],
    "pptx": [".ppt", ".odp"],
    "doc": [".docx", ".odt", ".rtf", ".txt"],
    "xls": [".xlsx", ".ods", ".csv"],
    "ppt": [".pptx", ".odp"],
    "odt": [".docx", ".doc", ".pdf", ".rtf", ".txt"],
    "ods": [".xlsx", ".xls", ".csv"],
    "odp": [".pptx", ".ppt", ".pdf"],
    "rtf": [".docx", ".doc", ".pdf", ".txt"],
    "txt": [".docx", ".pdf", ".odt", ".rtf"],
    "csv": [".xlsx", ".xls", ".ods"],
}


def soffice_available() -> bool:
    return shutil.which("soffice") is not None or shutil.which("libreoffice") is not None


def _soffice_binary() -> str:
    return shutil.which("soffice") or shutil.which("libreoffice") or "soffice"


def _run_soffice_convert(
    src: Path, out_format: str, out_dir: Path, timeout: int = 180, infilter: str | None = None
) -> Path:
    """Convert ``src`` to ``out_format`` into ``out_dir`` via headless LibreOffice."""
    cmd = [
        _soffice_binary(),
        "--headless",
        "--norestore",
        "--convert-to",
        out_format,
        "--outdir",
        str(out_dir),
    ]
    if infilter:
        cmd += [f"--infilter={infilter}"]
    cmd += [str(src)]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "LibreOffice (soffice) не найден. Установите его или используйте "
            "альтернативный маршрут (make_docx / make_xlsx / make_pptx)."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"LibreOffice не завершил конвертацию за {timeout} с: {src}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise RuntimeError(f"LibreOffice не смог конвертировать `{src}`: {detail}")
    produced = out_dir / f"{src.stem}.{out_format}"
    if not produced.is_file() or produced.stat().st_size <= 0:
        matches = sorted(out_dir.glob(f"{src.stem}*.{out_format}"))
        if matches:
            produced = matches[0]
        else:
            raise RuntimeError(
                f"LibreOffice не создал итоговый файл `{src.stem}.{out_format}` "
                f"для `{src}`."
            )
    return produced


def office_convert(src: str | Path, target: str | Path | None = None, out_format: str | None = None) -> str:
    """Convert an office document between formats.

    ``target`` may be an explicit output path or just a format like ``pdf``.
    When neither is given the most common modern mapping is applied
    (doc->docx, xls->xlsx, ppt->pptx, anything else -> pdf).
    """
    src = Path(src)
    if not src.is_file():
        return f"❌ Файл не найден: {src}"
    suffix = src.suffix.lower()

    if target:
        target_str = str(target)
        target_path = Path(target)
        if target_str.startswith("."):
            out_format = target_str.lower().lstrip(".")
            target = None
        elif target_path.suffix:
            out_format = target_path.suffix.lower().lstrip(".")
        else:
            # Bare format token like "xlsx" or "pdf".
            out_format = target_str.lower().lstrip(".")
            target = None
    out_format = (out_format or "").lower().lstrip(".")
    if not out_format:
        out_format = {
            ".doc": "docx",
            ".xls": "xlsx",
            ".ppt": "pptx",
            ".odt": "docx",
            ".ods": "xlsx",
            ".odp": "pptx",
        }.get(suffix, "pdf")
        target = None

    if out_format not in _SOFFICE_FORMATS:
        return f"❌ Неподдерживаемый формат конвертации: `{out_format}`."
    if suffix not in _SOFFICE_FORMATS[out_format]:
        return (
            f"❌ Конвертация `{suffix}` → `.{out_format}` не поддерживается. "
            f"Поддерживаемые исходники для .{out_format}: "
            + ", ".join(_SOFFICE_FORMATS[out_format])
        )
    if not soffice_available():
        return (
            "❌ LibreOffice не установлен — конвертация офисных форматов недоступна. "
            "Установите LibreOffice (`sudo apt install libreoffice`) и повторите."
        )

    infilter = "writer_pdf_import" if suffix == ".pdf" else None
    with tempfile.TemporaryDirectory(prefix="vortex_convert_") as tmp:
        out_dir = Path(tmp)
        try:
            produced = _run_soffice_convert(src, out_format, out_dir, infilter=infilter)
        except RuntimeError as exc:
            return f"❌ {exc}"
        if target is None:
            target = src.with_suffix(f".{out_format}")
        target = Path(target)
        if target.exists():
            from vortexcode.security import backup_before_overwrite

            backup_before_overwrite(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        import shutil as _shutil

        _shutil.copy2(str(produced), str(target))
        if not target.is_file() or target.stat().st_size <= 0:
            return f"❌ Конвертация не дала файла: {target}"
    return (
        f"✅ Конвертировано: {src.name} → {target} "
        f"({target.stat().st_size} байт)"
    )


def docx_to_pdf(src: str | Path, target: str | Path | None = None) -> str:
    src = Path(src)
    if not src.is_file():
        return f"❌ Файл не найден: {src}"
    if src.suffix.lower() not in (".docx", ".docm", ".doc", ".odt", ".rtf", ".txt", ".md"):
        return f"❌ `{src.suffix}` нельзя конвертировать в PDF напрямую. Используйте office_convert."
    if not soffice_available():
        return (
            "❌ LibreOffice не установлен — экспорт в PDF недоступен. "
            "Установите LibreOffice и повторите."
        )
    if target is None:
        target = src.with_suffix(".pdf")
    return office_convert(src, target, out_format="pdf")


def pdf_to_docx(src: str | Path, target: str | Path | None = None) -> str:
    src = Path(src)
    if not src.is_file():
        return f"❌ Файл не найден: {src}"
    if src.suffix.lower() != ".pdf":
        return f"❌ Ожидается .pdf, получен: {src}"
    if not soffice_available():
        return (
            "❌ LibreOffice не установлен — конвертация PDF→DOCX недоступна. "
            "Установите LibreOffice и повторите. Альтернатива: `read_document` "
            "извлечёт текст без конвертации."
        )
    if target is None:
        target = src.with_suffix(".docx")
    return office_convert(src, target, out_format="docx")


def convert_to_pdf(src: str | Path, target: str | Path | None = None) -> str:
    return docx_to_pdf(src, target)
