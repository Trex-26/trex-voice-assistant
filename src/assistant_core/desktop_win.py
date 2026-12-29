"""Windows 11 desktop device driver (Win32 + UI Automation + mss + pyautogui).

Safety guarantees:
- Foreground app, window title, browser URL (read-only UIA, no clipboard shortcuts),
  and redacted element labels are read BEFORE any screenshot can be captured.
- capture_screenshot() fails closed if get_foreground_context() was not called first.
- Screenshots capture strictly the foreground window bounds (never adjacent windows).
- Browser URLs that cannot be read or validated return None so PolicyGate blocks capture.
- No shell command execution: open_app allows bare executable names only via shell=False.
- Pre-action focus check aborts tap/type/scroll if the foreground window changed (TOCTOU guard).
- Click targets must fall strictly inside the captured foreground window bounds.
- pyautogui.FAILSAFE = True (moving mouse to a screen corner aborts immediately).
"""

from __future__ import annotations

import asyncio
import ctypes
import ipaddress
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlparse

from assistant_core.policy import PolicyConfig, load_policy
from assistant_core.schemas import (
    ActionProposal,
    ActionResult,
    ForegroundContext,
    Screenshot,
    UIElement,
)

_SAFE_EXE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.exe$", re.IGNORECASE)
_COORD_TARGET_RE = re.compile(r"^coord:(\d+),(\d+)$", re.IGNORECASE)
_WHITESPACE_OR_CTRL_RE = re.compile(r"[\s\x00-\x1f\x7f]")

_ADDRESS_BAR_IDS = frozenset({"addresseditbox", "urlbar-input", "omnibox-input"})
_ADDRESS_BAR_NAME_SUBSTRINGS = (
    "address and search bar",
    "address bar",
    "search or enter address",
    "search or type a web address",
    "location bar",
)
_URL_PLACEHOLDER_PREFIXES = (
    "search or enter",
    "search google or type",
    "search the web",
    "enter web address",
    "type a url",
)
_NOTIFICATION_HOSTS = frozenset(
    {
        "shellexperiencehost.exe",
        "phoneexperiencehost.exe",
        "yourphone.exe",
    }
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_dpi_awareness_initialized = False


def enable_dpi_awareness() -> bool:
    """Enable per-monitor DPI awareness on Windows so mss and pyautogui coordinates align."""
    global _dpi_awareness_initialized
    if _dpi_awareness_initialized:
        return True
    if sys.platform != "win32":
        return False
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        _dpi_awareness_initialized = True
        return True
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
            _dpi_awareness_initialized = True
            return True
        except Exception:
            return False


@dataclass(frozen=True)
class WindowRect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def center(self) -> tuple[int, int]:
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2

    def intersect(self, other: WindowRect) -> WindowRect | None:
        left = max(self.left, other.left)
        top = max(self.top, other.top)
        right = min(self.right, other.right)
        bottom = min(self.bottom, other.bottom)
        if right <= left or bottom <= top:
            return None
        return WindowRect(left=left, top=top, right=right, bottom=bottom)


@dataclass(frozen=True)
class ElementRect:
    label: str
    role: str
    rect: WindowRect


@dataclass(frozen=True)
class WindowSnapshot:
    hwnd: int
    app_id: str
    window_title: str
    window_rect: WindowRect | None
    context: ForegroundContext
    element_rects: tuple[ElementRect, ...]


def normalize_browser_url(raw: str | None) -> str | None:
    """Normalize a URL read from a browser address bar, failing closed to None if ambiguous.

    Chrome/Edge commonly omit the scheme (displaying e.g. 'docs.example.com/path').
    Only explicit http/https URLs or unambiguous bare hosts (domain.tld, localhost, IPv4)
    are accepted; internal schemes (chrome://, about:, javascript:, file://) return None.
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if _WHITESPACE_OR_CTRL_RE.search(text):
        return None
    lower = text.lower()
    if any(lower.startswith(prefix) for prefix in _URL_PLACEHOLDER_PREFIXES):
        return None

    if "://" in text:
        parsed = urlparse(text)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        return text

    # Reject non-http colon schemes like about:blank, javascript:..., data:...
    first_segment = text.split("/", 1)[0]
    if ":" in first_segment:
        # Allow host:port only (e.g., localhost:8000 or example.com:8443).
        host_part, port_part = first_segment.rsplit(":", 1)
        if not port_part.isdigit() or not host_part:
            return None
    else:
        host_part = first_segment

    host_lower = host_part.lower().rstrip(".")
    if not host_lower:
        return None

    is_localhost = host_lower == "localhost"
    is_ipv4 = False
    try:
        ipaddress.IPv4Address(host_lower)
        is_ipv4 = True
    except ValueError:
        pass
    is_domain = "." in host_lower and not host_lower.startswith(".") and not host_lower.endswith(".")

    if not (is_localhost or is_ipv4 or is_domain):
        return None

    scheme = "http" if (is_localhost or host_lower == "127.0.0.1") else "https"
    return f"{scheme}://{text}"


def validate_safe_executable_name(app_id: str) -> str:
    """Validate that open_app receives a bare .exe name with no path traversal, flags, or shell chars."""
    cleaned = (app_id or "").strip()
    if not _SAFE_EXE_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"Refused open_app target {app_id!r}: only bare executable names ending in .exe are allowed."
        )
    if ".." in cleaned:
        raise ValueError(f"Refused open_app target {app_id!r}: path traversal is forbidden.")
    return cleaned


def resolve_safe_executable(app_id: str) -> str:
    """Resolve a validated bare .exe name to an executable path without invoking a shell."""
    cleaned = validate_safe_executable_name(app_id)
    found = shutil.which(cleaned)
    if not found:
        raise FileNotFoundError(f"Executable {cleaned!r} was not found on PATH.")
    return found


def get_win32_foreground_basic() -> tuple[int, str, str, WindowRect | None]:
    """Read (hwnd, exe_basename, window_title, window_rect) via Win32 APIs (read-only)."""
    if sys.platform != "win32":
        return 0, "", "", None

    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    hwnd = int(user32.GetForegroundWindow() or 0)
    if hwnd == 0:
        return 0, "", "", None

    # Window title
    title_len = int(user32.GetWindowTextLengthW(hwnd))
    title = ""
    if title_len > 0:
        buf = ctypes.create_unicode_buffer(title_len + 1)
        user32.GetWindowTextW(hwnd, buf, title_len + 1)
        title = buf.value

    # Window bounds
    rect = wintypes.RECT()
    window_rect: WindowRect | None = None
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        candidate = WindowRect(
            left=int(rect.left),
            top=int(rect.top),
            right=int(rect.right),
            bottom=int(rect.bottom),
        )
        if candidate.width > 0 and candidate.height > 0:
            window_rect = candidate

    # Process ID -> executable basename (fails closed to "" on elevated/protected windows)
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    app_id = ""
    if pid.value:
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if handle:
            try:
                path_buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(len(path_buf))
                if kernel32.QueryFullProcessImageNameW(
                    handle, 0, path_buf, ctypes.byref(size)
                ):
                    full_path = path_buf.value
                    app_id = full_path.replace("/", "\\").rsplit("\\", 1)[-1].lower()
            finally:
                kernel32.CloseHandle(handle)

    return hwnd, app_id, title, window_rect


class WindowInspector(Protocol):
    def inspect_foreground(self) -> WindowSnapshot: ...
    def get_current_hwnd_and_app(self) -> tuple[int, str]: ...
    def close(self) -> None: ...


class ScreenCapturer(Protocol):
    def capture_rect(self, rect: WindowRect) -> tuple[bytes, int, int]: ...


class InputExecutor(Protocol):
    def click(self, x: int, y: int) -> None: ...
    def type_text(self, text: str) -> None: ...
    def scroll(self, direction: str, x: int, y: int, amount: int = 400) -> None: ...
    def launch_app(self, app_id: str) -> str: ...


class Win32UIAInspector:
    """Windows UI Automation inspector running on a dedicated COM-initialized single thread."""

    def __init__(
        self,
        policy_config: PolicyConfig,
        *,
        max_elements: int = 120,
        max_nodes: int = 250,
        max_depth: int = 8,
        walk_timeout_seconds: float = 1.5,
    ) -> None:
        self._policy_config = policy_config
        self._max_elements = max_elements
        self._max_nodes = max_nodes
        self._max_depth = max_depth
        self._walk_timeout_seconds = walk_timeout_seconds
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="win-uia")
        self._com_ready = False

    def _ensure_com_on_worker(self) -> None:
        if not self._com_ready and sys.platform == "win32":
            import uiautomation as auto

            self._com_init = auto.UIAutomationInitializerInThread()
            self._com_init.__enter__()
            self._com_ready = True

    def _matches_otp_pattern(self, text: str) -> bool:
        return any(p.search(text) for p in self._policy_config.otp_content_patterns)

    def _is_address_bar(self, control: object) -> bool:
        try:
            ctrl_type = getattr(control, "ControlTypeName", "") or ""
            if ctrl_type != "EditControl":
                return False
            auto_id = (getattr(control, "AutomationId", "") or "").strip().lower()
            name = (getattr(control, "Name", "") or "").strip().lower()
            if auto_id in _ADDRESS_BAR_IDS:
                return True
            return any(sub in name for sub in _ADDRESS_BAR_NAME_SUBSTRINGS)
        except Exception:
            return False

    def _read_control_value(self, control: object) -> str | None:
        try:
            vp = control.GetValuePattern()  # type: ignore[attr-defined]
            if vp is not None:
                val = vp.Value
                if isinstance(val, str):
                    return val
        except Exception:
            pass
        return None

    def _inspect_foreground_sync(self) -> WindowSnapshot:
        enable_dpi_awareness()
        hwnd, app_id, title, window_rect = get_win32_foreground_basic()
        is_browser = app_id in self._policy_config.browser_apps
        is_notif_host = app_id in _NOTIFICATION_HOSTS
        is_otp_surface = False
        has_otp_notification = False
        url: str | None = None
        elements: list[UIElement] = []
        element_rects: list[ElementRect] = []

        if hwnd == 0 or not app_id:
            return WindowSnapshot(
                hwnd=hwnd,
                app_id=app_id,
                window_title=title,
                window_rect=window_rect,
                context=ForegroundContext(
                    app_id=app_id,
                    window_title=title,
                    url=None,
                    is_browser=is_browser,
                    elements=[],
                    has_otp_notification=False,
                    is_otp_surface=False,
                ),
                element_rects=(),
            )

        if is_notif_host and (
            "notification" in title.lower()
            or "toast" in title.lower()
            or self._matches_otp_pattern(title)
        ):
            is_otp_surface = True
            has_otp_notification = True

        # Do not walk UIA tree of hard-blocked apps unnecessarily; return minimal context fast.
        if (
            app_id in self._policy_config.hard_blocked_apps
            or app_id in self._policy_config.otp_blocked_apps
            or is_otp_surface
        ):
            return WindowSnapshot(
                hwnd=hwnd,
                app_id=app_id,
                window_title=title,
                window_rect=window_rect,
                context=ForegroundContext(
                    app_id=app_id,
                    window_title=title,
                    url=None,
                    is_browser=is_browser,
                    elements=[],
                    has_otp_notification=has_otp_notification,
                    is_otp_surface=is_otp_surface,
                ),
                element_rects=(),
            )

        if sys.platform == "win32":
            self._ensure_com_on_worker()
            import uiautomation as auto

            deadline = time.monotonic() + self._walk_timeout_seconds
            try:
                root = auto.ControlFromHandle(hwnd)
            except Exception:
                root = None

            if root is not None:
                queue: deque[tuple[object, int]] = deque([(root, 0)])
                visited = 0
                while queue and visited < self._max_nodes and time.monotonic() < deadline:
                    ctrl, depth = queue.popleft()
                    visited += 1
                    try:
                        name = (getattr(ctrl, "Name", "") or "").strip()
                        ctrl_type = getattr(ctrl, "ControlTypeName", "") or "Control"
                    except Exception:
                        continue

                    if is_browser and url is None and self._is_address_bar(ctrl):
                        raw_url = self._read_control_value(ctrl)
                        url = normalize_browser_url(raw_url)

                    if name and len(elements) < self._max_elements and depth > 0:
                        looks_like_notif = is_notif_host or "toast" in ctrl_type.lower()
                        if looks_like_notif and self._matches_otp_pattern(name):
                            has_otp_notification = True
                            elements.append(
                                UIElement(
                                    label="[REDACTED_OTP_ELEMENT]",
                                    role=ctrl_type,
                                    is_notification=True,
                                    is_otp_redacted=True,
                                )
                            )
                        else:
                            elements.append(
                                UIElement(
                                    label=name,
                                    role=ctrl_type,
                                    is_notification=looks_like_notif,
                                    is_otp_redacted=False,
                                )
                            )
                            try:
                                br = ctrl.BoundingRectangle  # type: ignore[attr-defined]
                                if br is not None:
                                    el_rect = WindowRect(
                                        left=int(br.left),
                                        top=int(br.top),
                                        right=int(br.right),
                                        bottom=int(br.bottom),
                                    )
                                    if el_rect.width > 0 and el_rect.height > 0:
                                        if window_rect is not None:
                                            clipped = el_rect.intersect(window_rect)
                                            if clipped is not None:
                                                element_rects.append(
                                                    ElementRect(label=name, role=ctrl_type, rect=clipped)
                                                )
                                        else:
                                            element_rects.append(
                                                ElementRect(label=name, role=ctrl_type, rect=el_rect)
                                            )
                            except Exception:
                                pass

                    if depth < self._max_depth:
                        try:
                            children = ctrl.GetChildren()  # type: ignore[attr-defined]
                            for child in children:
                                queue.append((child, depth + 1))
                        except Exception:
                            continue

        return WindowSnapshot(
            hwnd=hwnd,
            app_id=app_id,
            window_title=title,
            window_rect=window_rect,
            context=ForegroundContext(
                app_id=app_id,
                window_title=title,
                url=url,
                is_browser=is_browser,
                elements=elements,
                has_otp_notification=has_otp_notification,
                is_otp_surface=is_otp_surface,
            ),
            element_rects=tuple(element_rects),
        )

    def inspect_foreground(self) -> WindowSnapshot:
        return self._executor.submit(self._inspect_foreground_sync).result()

    def get_current_hwnd_and_app(self) -> tuple[int, str]:
        hwnd, app_id, _, _ = get_win32_foreground_basic()
        return hwnd, app_id

    def close(self) -> None:
        if self._com_ready:
            def _teardown() -> None:
                try:
                    self._com_init.__exit__(None, None, None)
                except Exception:
                    pass
                self._com_ready = False

            try:
                self._executor.submit(_teardown).result(timeout=2.0)
            except Exception:
                pass
        self._executor.shutdown(wait=False)


class MssScreenCapturer:
    """In-memory PNG capture using mss, cropped strictly to the foreground window bounds."""

    def capture_rect(self, rect: WindowRect) -> tuple[bytes, int, int]:
        enable_dpi_awareness()
        import mss
        import mss.tools

        with mss.MSS() as sct:
            virtual = sct.monitors[0]
            virtual_rect = WindowRect(
                left=int(virtual["left"]),
                top=int(virtual["top"]),
                right=int(virtual["left"]) + int(virtual["width"]),
                bottom=int(virtual["top"]) + int(virtual["height"]),
            )
            region = rect.intersect(virtual_rect)
            if region is None:
                raise RuntimeError("Foreground window has no visible screen region to capture.")
            bbox = {
                "left": region.left,
                "top": region.top,
                "width": region.width,
                "height": region.height,
            }
            sct_img = sct.grab(bbox)
            png_bytes = mss.tools.to_png(sct_img.rgb, sct_img.size)
            return png_bytes, int(sct_img.width), int(sct_img.height)


class PyAutoGUIInputExecutor:
    """Input executor backed by pyautogui with FAILSAFE enabled and safe app launching."""

    def __init__(self, *, pause_seconds: float = 0.2, dry_run: bool = False) -> None:
        self.pause_seconds = pause_seconds
        self.dry_run = dry_run
        self._configured = False

    def _ensure_pyautogui(self):
        enable_dpi_awareness()
        import pyautogui

        if not self._configured:
            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = self.pause_seconds
            self._configured = True
        return pyautogui

    def click(self, x: int, y: int) -> None:
        if self.dry_run:
            return
        pag = self._ensure_pyautogui()
        pag.click(x=x, y=y)

    def type_text(self, text: str) -> None:
        if not text.isascii():
            raise ValueError(
                "Non-ASCII typing is not supported by pyautogui.write() on Windows in Phase 3."
            )
        if self.dry_run:
            return
        pag = self._ensure_pyautogui()
        pag.write(text, interval=0.01)

    def scroll(self, direction: str, x: int, y: int, amount: int = 400) -> None:
        if self.dry_run:
            return
        pag = self._ensure_pyautogui()
        d = direction.strip().lower()
        if d == "up":
            pag.scroll(amount, x=x, y=y)
        elif d == "down":
            pag.scroll(-amount, x=x, y=y)
        elif d == "right":
            pag.hscroll(amount, x=x, y=y)
        elif d == "left":
            pag.hscroll(-amount, x=x, y=y)
        else:
            raise ValueError(f"Unsupported scroll direction: {direction!r}")

    def launch_app(self, app_id: str) -> str:
        resolved = resolve_safe_executable(app_id)
        if not self.dry_run:
            subprocess.Popen([resolved], shell=False, close_fds=True)
        return resolved


class WindowsDesktopDriver:
    """Async DeviceDriver implementation for Windows 11 desktop."""

    def __init__(
        self,
        *,
        policy_config: PolicyConfig | None = None,
        inspector: WindowInspector | None = None,
        capturer: ScreenCapturer | None = None,
        executor: InputExecutor | None = None,
        dry_run: bool = False,
    ) -> None:
        self._policy_config = policy_config or load_policy()
        self._inspector = inspector or Win32UIAInspector(self._policy_config)
        self._capturer = capturer or MssScreenCapturer()
        self._executor = executor or PyAutoGUIInputExecutor(dry_run=dry_run)
        self.dry_run = dry_run

        self._last_snapshot: WindowSnapshot | None = None
        self._screenshot_sequence: int = 0

    def close(self) -> None:
        self._inspector.close()

    async def get_foreground_context(self) -> ForegroundContext:
        snapshot = await asyncio.to_thread(self._inspector.inspect_foreground)
        self._last_snapshot = snapshot
        return snapshot.context.model_copy(deep=True)

    async def capture_screenshot(self) -> Screenshot:
        if self._last_snapshot is None:
            raise RuntimeError(
                "get_foreground_context() must be called and policy-checked before capture_screenshot()."
            )
        rect = self._last_snapshot.window_rect
        if rect is None:
            raise RuntimeError("Foreground window bounds could not be determined.")
        png_bytes, width, height = await asyncio.to_thread(self._capturer.capture_rect, rect)
        self._screenshot_sequence += 1
        return Screenshot(
            image_bytes=png_bytes,
            mime_type="image/png",
            width=width,
            height=height,
            sequence_id=self._screenshot_sequence,
        )

    def _resolve_target_point(self, target: str) -> tuple[int, int]:
        assert self._last_snapshot is not None
        win_rect = self._last_snapshot.window_rect
        if win_rect is None:
            raise ValueError("Foreground window bounds unavailable.")

        coord_match = _COORD_TARGET_RE.fullmatch(target.strip())
        if coord_match:
            x, y = int(coord_match.group(1)), int(coord_match.group(2))
            if not win_rect.contains(x, y):
                raise ValueError(
                    f"Target coordinates ({x}, {y}) fall outside the foreground window bounds {win_rect}."
                )
            return x, y

        target_norm = target.strip().lower()
        for entry in self._last_snapshot.element_rects:
            if entry.label.strip().lower() == target_norm:
                cx, cy = entry.rect.center()
                if not win_rect.contains(cx, cy):
                    raise ValueError(
                        f"Resolved element {target!r} center ({cx}, {cy}) falls outside foreground window."
                    )
                return cx, cy

        raise ValueError(
            f"Target element {target!r} was not found in the current foreground UIA snapshot."
        )

    def _assert_same_foreground(self) -> None:
        if self._last_snapshot is None:
            raise RuntimeError("No foreground snapshot recorded before executing action.")
        cur_hwnd, cur_app = self._inspector.get_current_hwnd_and_app()
        if (
            cur_hwnd != self._last_snapshot.hwnd
            or cur_app.strip().lower() != self._last_snapshot.app_id.strip().lower()
        ):
            raise RuntimeError(
                f"Foreground window changed (expected {self._last_snapshot.app_id!r}, got {cur_app!r}); "
                "aborting action."
            )

    async def execute_action(self, action: ActionProposal) -> ActionResult:
        if action.type == "wait":
            seconds = float(action.value) if action.value is not None else 1.0
            await asyncio.sleep(seconds)
            return ActionResult(success=True, message=f"Waited {seconds:.2f}s")

        if action.type == "open_app":
            assert action.target is not None
            try:
                resolved = await asyncio.to_thread(self._executor.launch_app, action.target)
                mode = " (dry-run)" if self.dry_run else ""
                return ActionResult(success=True, message=f"Launched {resolved}{mode}")
            except Exception as exc:
                return ActionResult(success=False, message=str(exc))

        if action.type == "tap":
            assert action.target is not None
            try:
                self._assert_same_foreground()
                x, y = self._resolve_target_point(action.target)
                await asyncio.to_thread(self._executor.click, x, y)
                mode = " (dry-run)" if self.dry_run else ""
                return ActionResult(success=True, message=f"Clicked ({x}, {y}){mode}")
            except Exception as exc:
                return ActionResult(success=False, message=str(exc))

        if action.type == "type":
            assert action.target is not None and action.value is not None
            try:
                if not action.value.isascii():
                    raise ValueError(
                        "Non-ASCII typing is not supported by pyautogui.write() on Windows in Phase 3."
                    )
                self._assert_same_foreground()
                x, y = self._resolve_target_point(action.target)
                await asyncio.to_thread(self._executor.click, x, y)
                await asyncio.to_thread(self._executor.type_text, action.value)
                mode = " (dry-run)" if self.dry_run else ""
                return ActionResult(success=True, message=f"Typed into ({x}, {y}){mode}")
            except Exception as exc:
                return ActionResult(success=False, message=str(exc))

        if action.type == "scroll":
            assert action.target is not None
            try:
                self._assert_same_foreground()
                direction = (action.value or action.target).strip().lower()
                if action.value is not None:
                    x, y = self._resolve_target_point(action.target)
                else:
                    assert self._last_snapshot is not None and self._last_snapshot.window_rect is not None
                    x, y = self._last_snapshot.window_rect.center()
                await asyncio.to_thread(self._executor.scroll, direction, x, y)
                mode = " (dry-run)" if self.dry_run else ""
                return ActionResult(success=True, message=f"Scrolled {direction} at ({x}, {y}){mode}")
            except Exception as exc:
                return ActionResult(success=False, message=str(exc))

        return ActionResult(success=False, message=f"Unsupported device action type: {action.type!r}")
