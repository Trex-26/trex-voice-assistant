"""Global hotkeys via pynput emitting thread-safe Qt signals (never touch the LLM)."""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal

DEFAULT_HOTKEYS = {
    "pause": "<ctrl>+<alt>+p",
    "resume": "<ctrl>+<alt>+r",
    "stop": "<ctrl>+<alt>+s",
    "discard": "<ctrl>+<alt>+d",
}


class GlobalHotkeyManager(QObject):
    """Listens globally for Pause/Resume/Stop/Discard hotkeys on a background thread."""

    pause_requested = Signal()
    resume_requested = Signal()
    stop_requested = Signal()
    discard_requested = Signal()

    def __init__(self, bindings: dict[str, str] | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.bindings = dict(DEFAULT_HOTKEYS if bindings is None else bindings)
        self._listener: object | None = None
        self.status_message: str = "Not started"

    def start(self) -> bool:
        if self._listener is not None:
            return True
        try:
            from pynput import keyboard

            hotkey_map = {
                self.bindings["pause"]: lambda: self.pause_requested.emit(),
                self.bindings["resume"]: lambda: self.resume_requested.emit(),
                self.bindings["stop"]: lambda: self.stop_requested.emit(),
                self.bindings["discard"]: lambda: self.discard_requested.emit(),
            }
            listener = keyboard.GlobalHotKeys(hotkey_map)
            listener.start()
            self._listener = listener
            self.status_message = (
                f"Active: Pause {self.bindings['pause']} | Resume {self.bindings['resume']} | "
                f"Stop {self.bindings['stop']} | Discard {self.bindings['discard']}"
            )
            return True
        except Exception as exc:
            self._listener = None
            self.status_message = f"Global hotkeys unavailable: {exc}"
            return False

    def stop(self) -> None:
        listener = self._listener
        self._listener = None
        if listener is not None:
            try:
                listener.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
        self.status_message = "Stopped"
