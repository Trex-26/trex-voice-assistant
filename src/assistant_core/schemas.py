"""Strict Pydantic v2 schemas for the personal computer-use assistant core."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

ActionType = Literal[
    "tap",
    "type",
    "scroll",
    "open_app",
    "wait",
    "ask_user",
    "done",
]

VALID_SCROLL_DIRECTIONS = frozenset({"up", "down", "left", "right"})


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TaskState(str, Enum):
    IDLE = "idle"
    AWAITING_APPROVAL = "awaiting_approval"
    RUNNING = "running"
    PAUSED = "paused"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    AWAITING_USER_INPUT = "awaiting_user_input"
    DONE = "done"
    STOPPED = "stopped"
    FAILED = "failed"
    REFUSED = "refused"
    DISCARDED = "discarded"


TERMINAL_STATES = frozenset(
    {
        TaskState.DONE,
        TaskState.STOPPED,
        TaskState.FAILED,
        TaskState.REFUSED,
        TaskState.DISCARDED,
    }
)


class PolicyDecision(str, Enum):
    ALLOW = "allow"
    REQUIRE_CONFIRMATION = "require_confirmation"
    ASK_USER = "ask_user"
    DENY = "deny"


class PolicyResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: PolicyDecision
    rule: str | None = None
    reason: str
    capture_allowed: bool = False


class ActionProposal(BaseModel):
    """Single action proposed by the LLM. Never executed without schema + policy validation."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: ActionType
    target: str | None = Field(default=None, max_length=512)
    value: str | None = Field(default=None, max_length=2048)
    reason: str = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def validate_semantics(self) -> ActionProposal:
        self.reason = self.reason.strip()
        if not self.reason:
            raise ValueError("reason must not be blank")

        if self.target is not None:
            self.target = self.target.strip()
            if not self.target:
                self.target = None

        if self.type == "tap":
            if not self.target:
                raise ValueError("tap action requires a non-empty target")
        elif self.type == "type":
            if not self.target:
                raise ValueError("type action requires a non-empty target")
            if self.value is None:
                raise ValueError("type action requires a non-null string value")
        elif self.type == "scroll":
            if not self.target:
                raise ValueError("scroll action requires a direction or target")
            if self.value is not None and self.value.strip().lower() not in VALID_SCROLL_DIRECTIONS:
                raise ValueError("scroll value, if provided, must be up/down/left/right")
            if self.value is None and self.target.lower() not in VALID_SCROLL_DIRECTIONS:
                raise ValueError(
                    "scroll target must be up/down/left/right when value direction is omitted"
                )
        elif self.type == "open_app":
            if not self.target:
                raise ValueError("open_app action requires a non-empty target app id")
        elif self.type == "wait":
            if self.value is not None:
                try:
                    seconds = float(self.value)
                except ValueError as exc:
                    raise ValueError("wait value must be numeric seconds") from exc
                if not (0.0 < seconds <= 30.0):
                    raise ValueError("wait value must be > 0 and <= 30 seconds")
        elif self.type == "ask_user":
            if not (self.value and self.value.strip()) and not self.reason:
                raise ValueError("ask_user requires a question in value or reason")
        # done requires only non-empty reason
        return self


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key rejected: {key!r}")
        obj[key] = value
    return obj


def parse_action_json(raw: str) -> ActionProposal:
    """Strictly parse a single JSON object into an ActionProposal.

    Rejects markdown fences, surrounding prose, arrays, duplicate keys, extra fields,
    and invalid action types.
    """
    if not isinstance(raw, str):
        raise ValueError("Action payload must be a JSON string")
    stripped = raw.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        raise ValueError("Action payload must be a single raw JSON object")
    try:
        data = json.loads(stripped, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid action JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Action JSON root must be an object")
    required_keys = {"type", "target", "value", "reason"}
    actual_keys = set(data.keys())
    if actual_keys != required_keys:
        missing = sorted(required_keys - actual_keys)
        extra = sorted(actual_keys - required_keys)
        raise ValueError(f"Action JSON keys must match exactly {sorted(required_keys)} (missing={missing}, extra={extra})")
    try:
        return ActionProposal.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"Action schema validation failed: {exc}") from exc


class TaskPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, max_length=1000)
    allowed_apps: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)
    planned_steps: list[str] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def normalize(self) -> TaskPlan:
        self.goal = self.goal.strip()
        if not self.goal:
            raise ValueError("goal must not be blank")
        self.allowed_apps = [app.strip() for app in self.allowed_apps if app.strip()]
        self.allowed_domains = [d.strip().lower() for d in self.allowed_domains if d.strip()]
        self.planned_steps = [step.strip() for step in self.planned_steps if step.strip()]
        if not self.planned_steps:
            raise ValueError("planned_steps must contain at least one non-empty step")
        return self


class UIElement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    role: str = "element"
    is_notification: bool = False
    is_otp_redacted: bool = False


class ForegroundContext(BaseModel):
    """Metadata read BEFORE taking any screenshot."""

    model_config = ConfigDict(extra="forbid")

    app_id: str
    window_title: str = ""
    url: str | None = None
    is_browser: bool = False
    elements: list[UIElement] = Field(default_factory=list)
    has_otp_notification: bool = False
    is_otp_surface: bool = False


class Screenshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    image_bytes: bytes
    mime_type: str = "image/png"
    width: int = 1280
    height: int = 720
    captured_at: datetime = Field(default_factory=utc_now)
    sequence_id: int = 0


class ActionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    success: bool
    message: str = ""


class StepRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    task_id: str
    step_number: int
    action: ActionProposal | None = None
    policy_result: PolicyResult | None = None
    executed: bool = False
    execution_result: ActionResult | None = None
    note: str = ""
    app_id: str | None = None
    screenshot_sequence_id: int | None = None
    timestamp: datetime = Field(default_factory=utc_now)


class MessageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    task_id: str
    role: Literal["user", "assistant", "system", "policy"]
    content: str
    timestamp: datetime = Field(default_factory=utc_now)


class TaskRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    goal: str
    state: TaskState = TaskState.IDLE
    plan: TaskPlan | None = None
    approved_apps: list[str] = Field(default_factory=list)
    approved_domains: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    end_reason: str = ""
    version: int = 1
    source_device: str = "desktop"


class MemoryFact(BaseModel):
    """Explicitly user-stated or user-approved fact (never secrets/OTPs/PINs/cards)."""

    model_config = ConfigDict(extra="forbid")

    memory_id: str
    content: str = Field(min_length=1, max_length=1000)
    tags: list[str] = Field(default_factory=list)
    source: Literal["user", "approved_suggestion"] = "user"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    version: int = 1
    source_device: str = "desktop"


class RoutineStep(BaseModel):
    """Single saved step in a reusable routine; always re-verified at replay time."""

    model_config = ConfigDict(extra="forbid")

    step_number: int = Field(ge=1, le=30)
    action: ActionProposal
    expected_app_id: str | None = None
    expected_target: str | None = None


class RoutineRecord(BaseModel):
    """Reusable task template saved from a successful task."""

    model_config = ConfigDict(extra="forbid")

    routine_id: str
    name: str = Field(min_length=1, max_length=120)
    goal: str = Field(min_length=1, max_length=1000)
    allowed_apps: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)
    steps: list[RoutineStep] = Field(min_length=1, max_length=30)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    version: int = 1
    source_device: str = "desktop"
