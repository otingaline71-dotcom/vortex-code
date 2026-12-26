#!/usr/bin/env python3
"""Topmost Tk permission dialog for VortexCode computer-use actions.

Runs in a dedicated subprocess so it works even when the agent loop is inside a
Textual worker thread.  Prints a single JSON object to stdout:
``{"allowed": true|false, "remember_seconds": 0|600, "reason": "..."}``.
"""

from __future__ import annotations

import argparse
import json
import sys


def _parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="VortexCode permission request")
    parser.add_argument("--title", default="VortexCode — разрешение")
    parser.add_argument("--action", default="computer")
    parser.add_argument("--details", default="")
    parser.add_argument("--timeout", type=int, default=120)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    try:
        import tkinter as tk
    except Exception as exc:  # pragma: no cover - depends on system Tk
        print(json.dumps({"allowed": False, "remember_seconds": 0, "reason": f"tkinter unavailable: {exc}"}, ensure_ascii=False))
        return 2

    result = {"allowed": False, "remember_seconds": 0, "reason": "user closed dialog"}
    try:
        root = tk.Tk()
    except Exception as exc:
        print(json.dumps({"allowed": False, "remember_seconds": 0, "reason": f"no display: {exc}"}, ensure_ascii=False))
        return 2

    root.title(str(args.title))
    root.configure(bg="#1e1e2e")
    root.resizable(False, False)

    width, height = 640, 330
    try:
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 3)
        root.geometry(f"{width}x{height}+{x}+{y}")
    except Exception:
        pass

    def deny(reason: str = "user denied") -> None:
        result.update({"allowed": False, "remember_seconds": 0, "reason": reason})
        try:
            root.destroy()
        except Exception:
            pass

    def allow(seconds: int) -> None:
        result.update(
            {
                "allowed": True,
                "remember_seconds": int(seconds),
                "reason": "allowed for 10 minutes" if seconds else "allowed once",
            }
        )
        try:
            root.destroy()
        except Exception:
            pass

    frame = tk.Frame(root, bg="#1e1e2e", padx=24, pady=20)
    frame.pack(fill="both", expand=True)

    tk.Label(
        frame,
        text="◆  VORTEXCODE · ЗАПРОС РАЗРЕШЕНИЯ",
        font=("DejaVu Sans", 13, "bold"),
        fg="#b4befe",
        bg="#1e1e2e",
        anchor="w",
    ).pack(fill="x")

    tk.Label(
        frame,
        text=str(args.action),
        font=("DejaVu Sans", 11, "bold"),
        fg="#89b4fa",
        bg="#1e1e2e",
        anchor="w",
    ).pack(fill="x", pady=(16, 8))

    details_text = (args.details or "Агент запрашивает доступ к рабочему столу.")[:1400]
    tk.Label(
        frame,
        text=details_text,
        font=("DejaVu Sans", 10),
        fg="#cdd6f4",
        bg="#1e1e2e",
        justify="left",
        anchor="nw",
        wraplength=580,
    ).pack(fill="both", expand=True)

    countdown_var = tk.StringVar(value=f"Автозапрет через {max(1, int(args.timeout))} с")
    tk.Label(
        frame,
        textvariable=countdown_var,
        font=("DejaVu Sans", 9),
        fg="#6c7086",
        bg="#1e1e2e",
        anchor="w",
    ).pack(fill="x", pady=(8, 10))

    buttons = tk.Frame(frame, bg="#1e1e2e")
    buttons.pack(fill="x")

    def styled(text: str, command, bg: str, fg: str = "#11111b"):
        return tk.Button(
            buttons,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=bg,
            activeforeground=fg,
            relief="flat",
            padx=12,
            pady=7,
            cursor="hand2",
        )

    deny_btn = styled("Запретить", lambda: deny(), "#f38ba8")
    deny_btn.pack(side="left")
    styled("Разрешить 10 мин", lambda: allow(600), "#f9e2af").pack(side="right", padx=(8, 0))
    styled("Разрешить один раз", lambda: allow(0), "#a6e3a1").pack(side="right")

    root.protocol("WM_DELETE_WINDOW", lambda: deny("window closed"))
    root.bind("<Escape>", lambda _e: deny("escape pressed"))

    remaining = max(1, int(args.timeout))

    def tick() -> None:
        nonlocal remaining
        remaining -= 1
        if remaining <= 0:
            deny("permission timeout")
            return
        countdown_var.set(f"Автозапрет через {remaining} с")
        root.after(1000, tick)

    root.after(1000, tick)

    def force_front() -> None:
        try:
            root.attributes("-topmost", True)
            root.lift()
            root.focus_force()
            root.grab_set()
            root.bell()
        except Exception:
            pass

    force_front()
    root.after(150, force_front)
    root.after(500, force_front)
    try:
        deny_btn.focus_set()
    except Exception:
        pass

    try:
        root.mainloop()
    except Exception as exc:
        result.update({"allowed": False, "remember_seconds": 0, "reason": f"dialog error: {exc}"})

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
