"""Local offline voice input and control keyword spotting (Vosk + sounddevice).

Control keywords (Pause / Resume / Stop / Discard) are matched deterministically in
code and NEVER go through the LLM. Dictated task goals still go into the input box
for user review, intake hard-block checks, and explicit approval.
"""

from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, Signal

# Ordered highest-safety-priority first: stop/discard beat pause/resume if both appear.
_KEYWORD_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "discard",
        (
            re.compile(r"\bdiscard(\s+task)?\b", re.IGNORECASE),
            re.compile(r"\bdelete\s+task\b", re.IGNORECASE),
            re.compile(r"\bscrap\s+task\b", re.IGNORECASE),
        ),
    ),
    (
        "stop",
        (
            re.compile(r"\bemergency\s+stop\b", re.IGNORECASE),
            re.compile(r"\bstop(\s+(now|assistant|task))?\b", re.IGNORECASE),
            re.compile(r"\babort(\s+task)?\b", re.IGNORECASE),
            re.compile(r"\bhalt\b", re.IGNORECASE),
            re.compile(r"\bcancel\s+task\b", re.IGNORECASE),
        ),
    ),
    (
        "pause",
        (
            re.compile(r"\bpause(\s+(now|assistant|task))?\b", re.IGNORECASE),
            re.compile(r"\bhold\s+on\b", re.IGNORECASE),
        ),
    ),
    (
        "resume",
        (
            re.compile(r"\bresume(\s+(now|assistant|task))?\b", re.IGNORECASE),
            re.compile(r"\bcontinue(\s+task)?\b", re.IGNORECASE),
        ),
    ),
)

_EXACT_COMMAND_RULES: tuple[tuple[str, frozenset[str]], ...] = (
    ("discard", frozenset({"discard", "discard task", "delete task", "scrap task"})),
    ("stop", frozenset({"stop", "stop now", "stop task", "stop assistant", "emergency stop", "abort", "abort task", "halt", "cancel task"})),
    ("pause", frozenset({"pause", "pause now", "pause task", "pause assistant", "hold on"})),
    ("resume", frozenset({"resume", "resume now", "resume task", "resume assistant", "continue", "continue task"})),
)


def match_control_keyword(text: str, *, active_task: bool = True) -> str | None:
    """Return 'discard' | 'stop' | 'pause' | 'resume' | None.

    When `active_task=True` (task RUNNING/PAUSED), matches keywords anywhere inside
    partial or final transcripts for fastest possible safety response.
    When `active_task=False` (dictating a new task goal), only matches exact short commands
    so phrases like 'write stop sign' aren't swallowed as control commands.
    """
    cleaned = " ".join((text or "").strip().lower().split())
    if not cleaned:
        return None
    if not active_task:
        for command, phrases in _EXACT_COMMAND_RULES:
            if cleaned in phrases:
                return command
        return None
    for command, patterns in _KEYWORD_RULES:
        if any(p.search(cleaned) for p in patterns):
            return command
    return None


def default_vosk_model_path() -> Path | None:
    env = os.environ.get("VOSK_MODEL_PATH")
    if env and Path(env).is_dir():
        return Path(env)
    candidate = Path(__file__).resolve().parents[2] / "models" / "vosk-model-small-en-us-0.15"
    return candidate if candidate.is_dir() else None


class LocalVoiceListener(QObject):
    """Streaming local microphone listener powered by Vosk + sounddevice (no cloud calls)."""

    keyword_detected = Signal(str)  # 'pause' | 'resume' | 'stop' | 'discard'
    dictation_text = Signal(str, bool)  # text, is_final
    status_changed = Signal(str)

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        debounce_seconds: float = 1.0,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.sample_rate = sample_rate
        self.debounce_seconds = debounce_seconds
        self.model_path: Path | None = default_vosk_model_path()
        self.active_task_mode: bool = False
        self.dictate_mode: bool = False

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_keyword: str = ""
        self._last_keyword_time: float = 0.0

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def set_model_path(self, path: str | Path) -> None:
        p = Path(path)
        if not p.is_dir():
            raise FileNotFoundError(f"Vosk model directory not found: {p}")
        self.model_path = p

    def _maybe_emit_keyword(self, text: str) -> bool:
        cmd = match_control_keyword(text, active_task=self.active_task_mode)
        if cmd is None:
            return False
        now = time.monotonic()
        if cmd == self._last_keyword and (now - self._last_keyword_time) < self.debounce_seconds:
            return True
        self._last_keyword = cmd
        self._last_keyword_time = now
        self.keyword_detected.emit(cmd)
        return True

    def start(self) -> bool:
        if self.is_running:
            return True
        if self.model_path is None or not self.model_path.is_dir():
            self.status_changed.emit(
                "Voice model not configured. Extract vosk-model-small-en-us-0.15 and select its folder."
            )
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="vosk-voice", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.status_changed.emit("Voice: off")

    def _run_loop(self) -> None:
        try:
            import sounddevice as sd
            from vosk import KaldiRecognizer, Model, SetLogLevel

            SetLogLevel(-1)
            assert self.model_path is not None
            model = Model(str(self.model_path))
            rec = KaldiRecognizer(model, self.sample_rate)
            audio_q: queue.Queue[bytes] = queue.Queue()

            def _audio_cb(indata: bytes, _frames: int, _t: object, _status: object) -> None:
                if not self._stop_event.is_set():
                    audio_q.put(bytes(indata))

            self.status_changed.emit(f"Voice: listening locally ({self.model_path.name})")
            with sd.RawInputStream(
                samplerate=self.sample_rate,
                blocksize=4000,
                dtype="int16",
                channels=1,
                callback=_audio_cb,
            ):
                while not self._stop_event.is_set():
                    try:
                        data = audio_q.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    if rec.AcceptWaveform(data):
                        result = json.loads(rec.Result())
                        text = str(result.get("text") or "").strip()
                        if text:
                            hit = self._maybe_emit_keyword(text)
                            if self.dictate_mode and not hit:
                                self.dictation_text.emit(text, True)
                    else:
                        partial = json.loads(rec.PartialResult())
                        ptext = str(partial.get("partial") or "").strip()
                        if ptext:
                            if self.active_task_mode:
                                self._maybe_emit_keyword(ptext)
                            if self.dictate_mode:
                                self.dictation_text.emit(ptext, False)
        except Exception as exc:
            self.status_changed.emit(f"Voice unavailable: {exc}")
