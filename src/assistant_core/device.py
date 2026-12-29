"""Async device driver protocol (no OTP-reading or shell-execution methods)."""

from __future__ import annotations

from typing import Protocol

from assistant_core.schemas import ActionProposal, ActionResult, ForegroundContext, Screenshot


class DeviceDriver(Protocol):
    async def get_foreground_context(self) -> ForegroundContext:
        """Return foreground app, window title, URL (if browser), and redacted UI metadata.

        MUST be called and policy-checked BEFORE calling capture_screenshot().
        Implementations MUST NEVER expose OTP SMS/notification body text.
        """
        ...

    async def capture_screenshot(self) -> Screenshot:
        """Capture the current screen. Only invoked after foreground policy passes."""
        ...

    async def execute_action(self, action: ActionProposal) -> ActionResult:
        """Execute a single schema- and policy-validated action."""
        ...
