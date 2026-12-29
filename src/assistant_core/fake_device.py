"""Scriptable fake device driver for Phase 1 testing and CLI demos."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from assistant_core.schemas import (
    ActionProposal,
    ActionResult,
    ForegroundContext,
    Screenshot,
    UIElement,
)

# Valid 1x1 transparent PNG bytes so any image decoder or base64 encoder works cleanly.
MINIMAL_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


class FakeDevice:
    """In-memory DeviceDriver recording every call for deterministic tests."""

    def __init__(
        self,
        initial_context: ForegroundContext | None = None,
        *,
        context_provider: Callable[[int], ForegroundContext] | None = None,
        screenshot_delay: float = 0.0,
        action_delay: float = 0.0,
        on_execute: Callable[[ActionProposal], ActionResult | None] | None = None,
    ) -> None:
        self._context = initial_context or ForegroundContext(
            app_id="notepad.exe",
            window_title="notes.txt - Notepad",
            elements=[UIElement(label="Document editor", role="textbox")],
        )
        self._context_provider = context_provider
        self._screenshot_delay = screenshot_delay
        self._action_delay = action_delay
        self._on_execute = on_execute

        self.foreground_check_count = 0
        self.screenshot_count = 0
        self.executed_actions: list[ActionProposal] = []
        self.call_log: list[str] = []

    def set_context(self, context: ForegroundContext) -> None:
        self._context = context

    async def get_foreground_context(self) -> ForegroundContext:
        self.foreground_check_count += 1
        self.call_log.append(f"foreground:{self.foreground_check_count}")
        if self._context_provider is not None:
            self._context = self._context_provider(self.foreground_check_count)
        return self._context.model_copy(deep=True)

    async def capture_screenshot(self) -> Screenshot:
        if self._screenshot_delay > 0:
            await asyncio.sleep(self._screenshot_delay)
        self.screenshot_count += 1
        self.call_log.append(f"screenshot:{self.screenshot_count}")
        return Screenshot(
            image_bytes=MINIMAL_PNG_BYTES,
            mime_type="image/png",
            width=1280,
            height=720,
            sequence_id=self.screenshot_count,
        )

    async def execute_action(self, action: ActionProposal) -> ActionResult:
        if self._action_delay > 0:
            await asyncio.sleep(self._action_delay)
        self.executed_actions.append(action.model_copy(deep=True))
        self.call_log.append(f"execute:{action.type}:{action.target or ''}")
        if self._on_execute is not None:
            custom = self._on_execute(action)
            if custom is not None:
                return custom
        if action.type == "open_app" and action.target:
            self._context = ForegroundContext(
                app_id=action.target,
                window_title=f"{action.target}",
                elements=[UIElement(label="Main window", role="window")],
            )
        return ActionResult(success=True, message=f"Simulated {action.type}")
