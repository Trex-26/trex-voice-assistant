"""Async LLM adapter layer (LiteLLM + deterministic MockLLMAdapter for tests)."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

from assistant_core.schemas import (
    ActionProposal,
    ForegroundContext,
    Screenshot,
    TaskPlan,
    parse_action_json,
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

SYSTEM_PROMPT_TEMPLATE = """You are a personal computer-use assistant that proposes ONE UI action at a time.
Respond with ONLY a single raw JSON object matching this exact schema (no markdown fences, no extra text, no extra keys):
{{"type": "tap|type|scroll|open_app|wait|ask_user|done", "target": string_or_null, "value": string_or_null, "reason": "brief explanation"}}

Hard rules:
- You may ONLY propose actions for the user's approved goal and allowed apps.
- You have NO shell, command, or code execution capability.
- NEVER perform financial, payment, banking, UPI, wallet, shopping, subscription, or trading actions.
- NEVER read or enter OTPs, PINs, CVVs, or card numbers.
- {prompt_injection_notice}
- If anything is outside the approved goal/apps or unclear, return type "ask_user".
- When the goal is complete, return type "done".
"""


@dataclass(frozen=True)
class ModelConfig:
    """Configuration for the active LLM backend."""

    model: str = "ollama_chat/gemma4:e4b"
    api_base: str | None = "http://127.0.0.1:11434"
    context_window: int = 8192
    temperature: float = 0.0
    timeout_seconds: float = 60.0
    api_key: str | None = None

    def validate_network_safety(self) -> None:
        """Ensure Ollama is never pointed at or exposed on a non-loopback host."""
        lower_model = self.model.lower()
        if lower_model.startswith(("ollama/", "ollama_chat/")) and self.api_base:
            parsed = urlparse(self.api_base)
            host = (parsed.hostname or "").lower()
            if host not in LOOPBACK_HOSTS:
                raise ValueError(
                    f"Ollama api_base must use loopback ({sorted(LOOPBACK_HOSTS)}), got {self.api_base!r}"
                )


def build_action_messages(
    *,
    goal: str,
    allowed_apps: Sequence[str],
    allowed_domains: Sequence[str],
    step_number: int,
    max_steps: int,
    context: ForegroundContext,
    sanitized_elements: Sequence[str],
    screenshot: Screenshot,
    prompt_injection_notice: str,
    recent_history: Sequence[str] = (),
    relevant_memory: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Build chat messages with screen text strictly framed as untrusted data."""
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
        prompt_injection_notice=prompt_injection_notice
    )

    safe_title = (
        context.window_title.replace("</untrusted_screen_data>", "[/tag]")
        .replace("<untrusted_screen_data>", "[tag]")
    )
    safe_url = (
        (context.url or "")
        .replace("</untrusted_screen_data>", "[/tag]")
        .replace("<untrusted_screen_data>", "[tag]")
    )

    untrusted_lines = [
        f"app_id: {context.app_id}",
        f"window_title: {safe_title}",
    ]
    if context.is_browser:
        untrusted_lines.append(f"url: {safe_url}")
    if sanitized_elements:
        untrusted_lines.append("elements:")
        untrusted_lines.extend(f"  - {line}" for line in sanitized_elements)

    user_parts = [
        f"Goal: {goal}",
        f"Allowed apps: {list(allowed_apps)}",
        f"Allowed domains: {list(allowed_domains)}",
        f"Step: {step_number} / {max_steps}",
    ]
    if relevant_memory:
        user_parts.append("Relevant user facts: " + "; ".join(relevant_memory))
    if recent_history:
        user_parts.append("Recent steps:\n" + "\n".join(recent_history))
    user_parts.append(
        "<untrusted_screen_data>\n"
        + "\n".join(untrusted_lines)
        + "\n</untrusted_screen_data>"
    )
    user_parts.append("Propose the next single JSON action.")

    image_b64 = base64.b64encode(screenshot.image_bytes).decode("ascii")
    data_url = f"data:{screenshot.mime_type};base64,{image_b64}"

    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "\n\n".join(user_parts)},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]


class LLMAdapter(Protocol):
    async def propose_plan(
        self,
        goal: str,
        user_allowlist_apps: Sequence[str],
        user_allowlist_domains: Sequence[str],
    ) -> TaskPlan: ...

    async def propose_action(self, messages: list[dict[str, Any]]) -> str:
        """Return a raw JSON action string; caller strictly validates against schema."""
        ...


class LiteLLMAdapter:
    """Async LiteLLM adapter (defaults to local loopback Ollama gemma4:e4b)."""

    def __init__(self, config: ModelConfig | None = None) -> None:
        self.config = config or ModelConfig()
        self.config.validate_network_safety()

    async def propose_plan(
        self,
        goal: str,
        user_allowlist_apps: Sequence[str],
        user_allowlist_domains: Sequence[str],
    ) -> TaskPlan:
        import litellm

        self.config.validate_network_safety()
        messages = [
            {
                "role": "system",
                "content": (
                    "Create a concise plan JSON matching "
                    '{"goal": str, "allowed_apps": [str], "allowed_domains": [str], "planned_steps": [str]}. '
                    "Only pick apps/domains from the user allowlist. Never include financial or OTP tasks."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Goal: {goal}\n"
                    f"User allowlist apps: {list(user_allowlist_apps)}\n"
                    f"User allowlist domains: {list(user_allowlist_domains)}"
                ),
            },
        ]
        kwargs = self._build_kwargs(messages=messages, response_format=TaskPlan)
        try:
            response = await litellm.acompletion(**kwargs)
        except asyncio.CancelledError:
            raise
        content = response.choices[0].message.content
        if not isinstance(content, str):
            raise ValueError("Model returned non-text content for plan")
        return TaskPlan.model_validate_json(content)

    async def propose_action(self, messages: list[dict[str, Any]]) -> str:
        import litellm

        self.config.validate_network_safety()
        kwargs = self._build_kwargs(messages=messages, response_format=ActionProposal)
        try:
            response = await litellm.acompletion(**kwargs)
        except asyncio.CancelledError:
            raise
        content = response.choices[0].message.content
        if not isinstance(content, str):
            raise ValueError("Model returned non-text content for action")
        return content

    def _build_kwargs(
        self,
        *,
        messages: list[dict[str, Any]],
        response_format: type[Any],
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
            "timeout": self.config.timeout_seconds,
            "response_format": response_format,
        }
        if self.config.api_base:
            kwargs["api_base"] = self.config.api_base
        if self.config.api_key:
            kwargs["api_key"] = self.config.api_key
        if self.config.model.lower().startswith(("ollama/", "ollama_chat/")):
            kwargs["extra_body"] = {"options": {"num_ctx": self.config.context_window}}
        return kwargs


class MockLLMAdapter:
    """Deterministic async mock LLM for tests and offline Phase 1 demos."""

    def __init__(
        self,
        responses: Sequence[str | ActionProposal] | None = None,
        *,
        plan: TaskPlan | None = None,
        delay_seconds: float = 0.0,
        per_call_delay: Sequence[float] | None = None,
        response_factory: Callable[[int, list[dict[str, Any]]], Awaitable[str] | str] | None = None,
    ) -> None:
        self._responses = list(responses or [])
        self._plan = plan
        self._delay_seconds = delay_seconds
        self._per_call_delay = list(per_call_delay or [])
        self._response_factory = response_factory

        self.plan_calls = 0
        self.action_calls = 0
        self.cancelled_calls = 0
        self.received_messages: list[list[dict[str, Any]]] = []
        self.call_started = asyncio.Event()

    async def propose_plan(
        self,
        goal: str,
        user_allowlist_apps: Sequence[str],
        user_allowlist_domains: Sequence[str],
    ) -> TaskPlan:
        self.plan_calls += 1
        if self._plan is not None:
            return self._plan.model_copy(deep=True)
        return TaskPlan(
            goal=goal,
            allowed_apps=list(user_allowlist_apps),
            allowed_domains=list(user_allowlist_domains),
            planned_steps=[f"Complete goal safely: {goal}"],
        )

    async def propose_action(self, messages: list[dict[str, Any]]) -> str:
        idx = self.action_calls
        self.action_calls += 1
        self.received_messages.append(messages)
        self.call_started.set()

        delay = (
            self._per_call_delay[idx]
            if idx < len(self._per_call_delay)
            else self._delay_seconds
        )
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            if self._response_factory is not None:
                result = self._response_factory(idx, messages)
                if asyncio.iscoroutine(result):
                    result = await result
                return str(result)
            if idx < len(self._responses):
                item = self._responses[idx]
                return item.model_dump_json() if isinstance(item, ActionProposal) else item
            return ActionProposal(
                type="done", target=None, value=None, reason="Mock queue exhausted"
            ).model_dump_json()
        except asyncio.CancelledError:
            self.cancelled_calls += 1
            raise


__all__ = [
    "LLMAdapter",
    "LiteLLMAdapter",
    "MockLLMAdapter",
    "ModelConfig",
    "build_action_messages",
    "parse_action_json",
]
