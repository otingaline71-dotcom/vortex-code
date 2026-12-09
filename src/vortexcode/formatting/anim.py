"""Small terminal animations for long-running model calls."""

from __future__ import annotations

import os
import sys
import threading
import time

_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_COLOR = "\033[36m"
_RESET = "\033[0m"


class ThinkingSpinner:
    """Animated 'model is thinking' indicator written to stderr.

    Non-TTY sessions (CI, pipes) get no animation so logs stay clean.
    """

    def __init__(self, label: str = "Vortex думает") -> None:
        self.label = label
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at = 0.0
        self._running = False
        self._drew = False

    @property
    def running(self) -> bool:
        return self._running

    @staticmethod
    def _tty() -> bool:
        try:
            return bool(sys.stderr and sys.stderr.isatty())
        except Exception:
            return False

    def start(self) -> "ThinkingSpinner":
        if self._running or not self._tty():
            return self
        if os.environ.get("VORTEX_NO_ANIM", "").strip().lower() in {"1", "true", "yes", "on"}:
            return self
        self._stop.clear()
        self._started_at = time.monotonic()
        self._running = True
        self._thread = threading.Thread(target=self._spin, name="vortex-thinking", daemon=True)
        self._thread.start()
        return self

    def _phase(self, elapsed: float) -> str:
        if elapsed < 6:
            return "думаю"
        if elapsed < 20:
            return "генерирую ответ"
        return "всё ещё работаю"

    def _spin(self) -> None:
        index = 0
        try:
            # Do not flash for fast responses: show the animation only after 0.35 s.
            if self._stop.wait(0.35):
                return
            while not self._stop.is_set():
                elapsed = time.monotonic() - self._started_at
                frame = _FRAMES[index % len(_FRAMES)]
                phase = self._phase(elapsed)
                sys.stderr.write(
                    f"\r\033[2K{_COLOR}{frame} {self.label} · {phase} · {elapsed:.0f}с{_RESET}"
                )
                sys.stderr.flush()
                self._drew = True
                index += 1
                self._stop.wait(0.09)
        except Exception:
            pass

    def stop(self) -> None:
        if not self._running:
            return
        self._stop.set()
        self._running = False
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.0)
        self._thread = None
        if self._drew and self._tty():
            try:
                sys.stderr.write("\r\033[2K")
                sys.stderr.flush()
            except Exception:
                pass
        self._drew = False

    def __enter__(self) -> "ThinkingSpinner":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
