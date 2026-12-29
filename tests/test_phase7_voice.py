"""Phase 7 voice keyword spotting & PySide6 bypass-LLM integration tests."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from assistant_core.keystore import InMemorySecretStore
from assistant_core.llm import MockLLMAdapter
from assistant_desktop.voice import LocalVoiceListener, match_control_keyword


@pytest.mark.parametrize(
    ("utterance", "active_task", "expected"),
    [
        ("stop", True, "stop"),
        ("please stop now", True, "stop"),
        ("emergency stop", True, "stop"),
        ("abort task", True, "stop"),
        ("pause", True, "pause"),
        ("hold on for a second", True, "pause"),
        ("resume", True, "resume"),
        ("continue task", True, "resume"),
        ("discard", True, "discard"),
        ("delete task please", True, "discard"),
        ("stop and discard task", True, "discard"),  # discard takes highest priority
        ("open notepad and write meeting notes", True, None),
        # When dictating a new task (inactive), embedded words shouldn't trigger control commands:
        ("write stop sign in notepad", False, None),
        ("pause", False, "pause"),
        ("stop now", False, "stop"),
        ("discard task", False, "discard"),
        ("   ", True, None),
    ],
)
def test_match_control_keyword(utterance: str, active_task: bool, expected: str | None) -> None:
    assert match_control_keyword(utterance, active_task=active_task) == expected


def test_voice_listener_debounce_and_missing_model_graceful() -> None:
    listener = LocalVoiceListener(debounce_seconds=1.0)
    listener.model_path = None
    status_msgs: list[str] = []
    emitted: list[str] = []
    listener.status_changed.connect(status_msgs.append)
    listener.keyword_detected.connect(emitted.append)

    assert listener.start() is False
    assert status_msgs and "not configured" in status_msgs[0].lower()

    listener.active_task_mode = True
    assert listener._maybe_emit_keyword("stop") is True
    assert listener._maybe_emit_keyword("stop now") is True  # debounced
    assert emitted == ["stop"]
    assert listener._maybe_emit_keyword("discard") is True  # different command fires immediately
    assert emitted == ["stop", "discard"]


def test_voice_stop_keyword_cancels_slow_llm_without_calling_llm(tmp_path: Path) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from assistant_desktop.bridge import AsyncCoreBridge
    from assistant_desktop.hardware import HardwareProfile
    from assistant_desktop.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    ks = InMemorySecretStore()
    slow_llm = MockLLMAdapter(delay_seconds=5.0)
    bridge = AsyncCoreBridge(
        db_path=tmp_path / "voice_stop.db",
        secret_store=ks,
        hardware=HardwareProfile("Windows 11", 15.6, 4.0, "RTX 2050"),
        llm_override=slow_llm,
    )
    bridge.start()
    win = MainWindow(bridge=bridge)
    try:
        bridge.set_allowlist(["notepad.exe"], [])
        bridge.submit_task("Write long note in Notepad")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and bridge.controller.state.value != "awaiting_approval":
            app.processEvents()
            time.sleep(0.05)

        bridge.approve_task()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not slow_llm.call_started.is_set():
            app.processEvents()
            time.sleep(0.05)

        calls_before = slow_llm.action_calls
        # Emit voice keyword directly — bypasses LLM and cancels in-flight call!
        win.voice.keyword_detected.emit("stop")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and bridge.controller.state.value != "stopped":
            app.processEvents()
            time.sleep(0.05)

        assert bridge.controller.state.value == "stopped"
        assert slow_llm.action_calls == calls_before
        assert slow_llm.cancelled_calls == 1
    finally:
        win.close()
