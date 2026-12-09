"""Single-window Tkinter code editor for VortexCode projects."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

TEXT_EXTENSIONS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".scss", ".json", ".md",
    ".txt", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sh", ".bat", ".sql",
    ".c", ".h", ".cpp", ".hpp", ".go", ".rs", ".java", ".kt", ".rb", ".php",
}


def _list_files(root: Path) -> list[Path]:
    rows: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        parts = path.relative_to(root).parts
        if any(p in (".git", ".venv", "node_modules", "__pycache__", "dist", "build") for p in parts):
            continue
        if path.suffix.lower() in TEXT_EXTENSIONS:
            rows.append(path)
        if len(rows) >= 500:
            break
    return sorted(rows)


def _write_context(root: Path, files: list[Path]) -> Path:
    context = {
        "project": root.name,
        "path": str(root),
        "files": [str(p.relative_to(root)) for p in files if root in p.parents],
        "updated_at": time.time(),
    }
    path = root / ".vortex_context.json"
    path.write_text(json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _lock_path(root: Path) -> Path:
    return root / ".vortex_editor.lock"


def _already_running(root: Path) -> int | None:
    lock = _lock_path(root)
    if not lock.exists():
        return None
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
        return pid
    except OSError:
        return None


def run_editor(path: str | Path, file: str | None = None) -> int:
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        print(f"Папка не найдена: {root}", file=sys.stderr)
        return 1
    existing = _already_running(root)
    if existing:
        print(f"Окно редактора для {root.name} уже открыто (PID {existing}).")
        return 0
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and sys.platform.startswith("linux"):
        print("Нет графического окружения (DISPLAY/WAYLAND_DISPLAY). Откройте файл в обычном редакторе.", file=sys.stderr)
        return 1
    try:
        import tkinter as tk
        from tkinter import messagebox
    except Exception as exc:
        print(f"Tkinter недоступен: {exc}", file=sys.stderr)
        return 1

    files = _list_files(root)
    if not files:
        print("В папке нет текстовых файлов.", file=sys.stderr)
        return 1
    opened: set[Path] = set()

    window = tk.Tk()
    window.title(f"VortexCode Editor — {root.name}")
    window.geometry("1100x700")
    _lock_path(root).write_text(str(os.getpid()), encoding="utf-8")

    frame = tk.Frame(window)
    frame.pack(fill=tk.BOTH, expand=True)
    left = tk.Frame(frame, width=280)
    left.pack(side=tk.LEFT, fill=tk.Y)
    right = tk.Frame(frame)
    right.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

    listbox = tk.Listbox(left, activestyle="dotbox")
    listbox.pack(fill=tk.BOTH, expand=True)
    for path_item in files:
        listbox.insert(tk.END, str(path_item.relative_to(root)))

    status = tk.StringVar(value="Готово")
    text = tk.Text(right, undo=True, wrap="none")
    text.pack(fill=tk.BOTH, expand=True)
    bottom = tk.Label(right, textvariable=status, anchor="w")
    bottom.pack(fill=tk.X)
    current: dict[str, Path] = {"path": files[0]}
    text.insert("1.0", files[0].read_text(encoding="utf-8", errors="replace"))
    opened.add(files[0])

    def load(path_item: Path) -> None:
        if not path_item.exists():
            return
        current["path"] = path_item
        text.delete("1.0", tk.END)
        text.insert("1.0", path_item.read_text(encoding="utf-8", errors="replace"))
        opened.add(path_item)
        status.set(f"Открыт: {path_item.relative_to(root)}")

    def on_select(_event=None) -> None:
        selection = listbox.curselection()
        if selection:
            load(files[selection[0]])

    listbox.bind("<<ListboxSelect>>", on_select)

    def save() -> None:
        target = current["path"]
        try:
            if target.exists() and not (target.parent / (target.name + ".bak")).exists():
                shutil.copy2(target, target.parent / (target.name + ".bak"))
            target.write_text(text.get("1.0", "end-1c"), encoding="utf-8")
            status.set(f"Сохранено: {target.relative_to(root)}")
        except OSError as exc:
            messagebox.showerror("VortexCode", f"Не удалось сохранить: {exc}")

    def add_context() -> None:
        opened.add(current["path"])
        ctx = _write_context(root, sorted(opened))
        status.set(f"В контекст: {len(opened)} файл(ов) → {ctx.name}")

    toolbar = tk.Frame(right)
    toolbar.pack(fill=tk.X, before=text)
    tk.Button(toolbar, text="💾 Сохранить", command=save).pack(side=tk.LEFT)
    tk.Button(toolbar, text="➕ В контекст", command=add_context).pack(side=tk.LEFT)
    tk.Button(toolbar, text="📂 Папка", command=lambda: _open_folder(root)).pack(side=tk.LEFT)

    if file:
        target = root / file if not Path(file).is_absolute() else Path(file)
        if target.is_file() and root in target.resolve().parents:
            index = files.index(target.resolve()) if target.resolve() in files else -1
            if index >= 0:
                listbox.selection_set(index)
                load(files[index])

    def on_close() -> None:
        try:
            _write_context(root, sorted(opened))
        except OSError:
            pass
        try:
            _lock_path(root).unlink(missing_ok=True)
        except OSError:
            pass
        window.destroy()

    window.protocol("WM_DELETE_WINDOW", on_close)
    window.mainloop()
    try:
        _lock_path(root).unlink(missing_ok=True)
    except OSError:
        pass
    return 0


def _open_folder(root: Path) -> None:
    opener = "xdg-open" if shutil.which("xdg-open") else ("open" if shutil.which("open") else None)
    if opener:
        subprocess.Popen([opener, str(root)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launch_editor(path: str | Path, file: str | None = None) -> subprocess.Popen | None:
    """Start the single-window editor in a background process."""
    root = Path(path).expanduser().resolve()
    if _already_running(root):
        return None
    try:
        return subprocess.Popen(
            [sys.executable, "-m", "vortexcode.desktop.editor", str(root), *([file] if file else [])],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="VortexCode single-window Tkinter editor")
    parser.add_argument("path", help="Project directory")
    parser.add_argument("file", nargs="?", help="Optional file to open")
    args = parser.parse_args()
    return run_editor(args.path, args.file)


if __name__ == "__main__":
    raise SystemExit(main())
