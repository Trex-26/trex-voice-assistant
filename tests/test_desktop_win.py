"""Phase 3 Windows desktop driver tests (unit + PolicyGate/TaskController integration)."""

from __future__ import annotations

import pytest

from assistant_core.controller import TaskController
from assistant_core.desktop_win import (
    ElementRect,
    WindowRect,
    WindowSnapshot,
    WindowsDesktopDriver,
    normalize_browser_url,
    validate_safe_executable_name,
)
from assistant_core.fake_device import MINIMAL_PNG_BYTES
from assistant_core.llm import MockLLMAdapter
from assistant_core.policy import PolicyGate
from assistant_core.schemas import (
    ActionProposal,
    ForegroundContext,
    TaskState,
    UIElement,
)


class FakeInspector:
    def __init__(self, snapshot: WindowSnapshot) -> None:
        self.snapshot = snapshot
        self.current_hwnd = snapshot.hwnd
        self.current_app = snapshot.app_id
        self.closed = False

    def inspect_foreground(self) -> WindowSnapshot:
        return self.snapshot

    def get_current_hwnd_and_app(self) -> tuple[int, str]:
        return self.current_hwnd, self.current_app

    def close(self) -> None:
        self.closed = True


class FakeCapturer:
    def __init__(self) -> None:
        self.captured_rects: list[WindowRect] = []

    def capture_rect(self, rect: WindowRect) -> tuple[bytes, int, int]:
        self.captured_rects.append(rect)
        return MINIMAL_PNG_BYTES, rect.width, rect.height


class FakeExecutor:
    def __init__(self) -> None:
        self.clicks: list[tuple[int, int]] = []
        self.typed: list[str] = []
        self.scrolls: list[tuple[str, int, int, int]] = []
        self.launched: list[str] = []

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))

    def type_text(self, text: str) -> None:
        if not text.isascii():
            raise ValueError("Non-ASCII typing is not supported")
        self.typed.append(text)

    def scroll(self, direction: str, x: int, y: int, amount: int = 400) -> None:
        self.scrolls.append((direction, x, y, amount))

    def launch_app(self, app_id: str) -> str:
        validate_safe_executable_name(app_id)
        self.launched.append(app_id)
        return f"C:\\Windows\\System32\\{app_id}"


def _notepad_snapshot(
    *,
    hwnd: int = 101,
    app_id: str = "notepad.exe",
    url: str | None = None,
    is_browser: bool = False,
    elements: list[UIElement] | None = None,
    element_rects: tuple[ElementRect, ...] | None = None,
) -> WindowSnapshot:
    win_rect = WindowRect(left=100, top=100, right=900, bottom=700)
    els = (
        elements
        if elements is not None
        else [UIElement(label="Text Editor", role="DocumentControl")]
    )
    rects = (
        element_rects
        if element_rects is not None
        else (
            ElementRect(
                label="Text Editor",
                role="DocumentControl",
                rect=WindowRect(left=120, top=160, right=880, bottom=680),
            ),
        )
    )
    return WindowSnapshot(
        hwnd=hwnd,
        app_id=app_id,
        window_title="notes.txt - Notepad",
        window_rect=win_rect,
        context=ForegroundContext(
            app_id=app_id,
            window_title="notes.txt - Notepad",
            url=url,
            is_browser=is_browser,
            elements=els,
        ),
        element_rects=rects,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://docs.example.com/guide", "https://docs.example.com/guide"),
        ("http://localhost:8000/test", "http://localhost:8000/test"),
        ("docs.example.com/getting-started", "https://docs.example.com/getting-started"),
        ("localhost:8000/api", "http://localhost:8000/api"),
        ("127.0.0.1:5000/health", "http://127.0.0.1:5000/health"),
        (None, None),
        ("", None),
        ("   ", None),
        ("about:blank", None),
        ("chrome://settings", None),
        ("edge://history", None),
        ("file:///C:/Users/me/secret.txt", None),
        ("javascript:alert(1)", None),
        ("how to make pasta", None),
        ("Search Google or type a URL", None),
        ("example.com", "https://example.com"),
    ],
)
def test_normalize_browser_url(raw: str | None, expected: str | None) -> None:
    assert normalize_browser_url(raw) == expected


@pytest.mark.parametrize(
    "bad_app",
    [
        "",
        "cmd.exe /c whoami",
        "../evil.exe",
        "C:\\Windows\\System32\\cmd.exe",
        "powershell.exe;calc.exe",
        "-flag.exe",
        "notepad",
        "https://example.com",
    ],
)
def test_validate_safe_executable_rejects_unsafe_targets(bad_app: str) -> None:
    with pytest.raises(ValueError):
        validate_safe_executable_name(bad_app)


def test_validate_safe_executable_accepts_bare_exe() -> None:
    assert validate_safe_executable_name("notepad.exe") == "notepad.exe"
    assert validate_safe_executable_name("  calc.exe ") == "calc.exe"


async def test_capture_screenshot_refused_before_foreground_check() -> None:
    inspector = FakeInspector(_notepad_snapshot())
    capturer = FakeCapturer()
    driver = WindowsDesktopDriver(
        inspector=inspector, capturer=capturer, executor=FakeExecutor()
    )
    with pytest.raises(RuntimeError, match="get_foreground_context"):
        await driver.capture_screenshot()
    assert capturer.captured_rects == []


async def test_tap_type_scroll_bounds_and_toctou_focus_guard() -> None:
    inspector = FakeInspector(_notepad_snapshot())
    capturer = FakeCapturer()
    executor = FakeExecutor()
    driver = WindowsDesktopDriver(
        inspector=inspector, capturer=capturer, executor=executor
    )

    await driver.get_foreground_context()
    shot = await driver.capture_screenshot()
    assert shot.width == 800 and shot.height == 600
    assert capturer.captured_rects == [WindowRect(100, 100, 900, 700)]

    # Valid element type clicks inside element center (500, 420) and types ASCII text
    res = await driver.execute_action(
        ActionProposal(type="type", target="Text Editor", value="Hello", reason="Type note")
    )
    assert res.success is True
    assert executor.clicks == [(500, 420)]
    assert executor.typed == ["Hello"]

    # Non-ASCII typing reports explicit failure instead of silently dropping characters
    res_uni = await driver.execute_action(
        ActionProposal(type="type", target="Text Editor", value="₹500", reason="Unicode test")
    )
    assert res_uni.success is False
    assert "Non-ASCII" in res_uni.message

    # Coordinate outside foreground window bounds is rejected
    res_oob = await driver.execute_action(
        ActionProposal(type="tap", target="coord:50,50", value=None, reason="Outside window")
    )
    assert res_oob.success is False
    assert "outside" in res_oob.message.lower()

    # Valid scroll at window center
    res_scroll = await driver.execute_action(
        ActionProposal(type="scroll", target="down", value=None, reason="Scroll down")
    )
    assert res_scroll.success is True
    assert executor.scrolls == [("down", 500, 400, 400)]

    # TOCTOU focus change aborts before clicking
    inspector.current_hwnd = 999
    inspector.current_app = "com.snapwork.hdfc"
    res_toctou = await driver.execute_action(
        ActionProposal(type="tap", target="Text Editor", value=None, reason="Stale click")
    )
    assert res_toctou.success is False
    assert "changed" in res_toctou.message.lower()
    assert len(executor.clicks) == 1  # only the valid ASCII type clicked


async def test_controller_with_windows_driver_blocks_bank_and_unreadable_url_zero_captures() -> None:
    # 1. Banking app mistakenly allowlisted -> 0 captures
    bank_inspector = FakeInspector(
        _notepad_snapshot(app_id="com.snapwork.hdfc", elements=[UIElement(label="Balance")])
    )
    bank_capturer = FakeCapturer()
    bank_driver = WindowsDesktopDriver(
        inspector=bank_inspector, capturer=bank_capturer, executor=FakeExecutor()
    )
    ctrl1 = TaskController(
        policy=PolicyGate(user_allowlist_apps=["com.snapwork.hdfc"]),
        llm=MockLLMAdapter(),
        device=bank_driver,
    )
    await ctrl1.submit_task("Inspect window")
    ctrl1.approve()
    final1 = await ctrl1.wait()
    assert final1 is not None and final1.state == TaskState.STOPPED
    assert bank_capturer.captured_rects == []

    # 2. Browser with unreadable URL -> 0 captures
    br_inspector = FakeInspector(
        _notepad_snapshot(app_id="chrome.exe", url=None, is_browser=True, elements=[])
    )
    br_capturer = FakeCapturer()
    br_driver = WindowsDesktopDriver(
        inspector=br_inspector, capturer=br_capturer, executor=FakeExecutor()
    )
    ctrl2 = TaskController(
        policy=PolicyGate(
            user_allowlist_apps=["chrome.exe"], user_allowlist_domains=["example.com"]
        ),
        llm=MockLLMAdapter(),
        device=br_driver,
    )
    await ctrl2.submit_task("Read example docs")
    ctrl2.approve()
    final2 = await ctrl2.wait()
    assert final2 is not None and final2.state == TaskState.STOPPED
    assert br_capturer.captured_rects == []


async def test_controller_with_windows_driver_dry_run_notepad() -> None:
    inspector = FakeInspector(_notepad_snapshot())
    capturer = FakeCapturer()
    executor = FakeExecutor()
    driver = WindowsDesktopDriver(
        inspector=inspector, capturer=capturer, executor=executor, dry_run=True
    )
    llm = MockLLMAdapter(
        responses=[
            ActionProposal(
                type="type", target="Text Editor", value="Phase 3 OK", reason="Write note"
            ),
            ActionProposal(type="done", target=None, value=None, reason="Done"),
        ]
    )
    ctrl = TaskController(
        policy=PolicyGate(user_allowlist_apps=["notepad.exe"]),
        llm=llm,
        device=driver,
    )
    await ctrl.submit_task("Write a note in Notepad")
    ctrl.approve()
    final = await ctrl.wait()
    assert final is not None and final.state == TaskState.DONE
    assert len(capturer.captured_rects) == 2
    assert executor.typed == ["Phase 3 OK"]
