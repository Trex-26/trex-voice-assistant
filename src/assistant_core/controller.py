"""Async task controller enforcing approval, cancellation, pause/resume, and policy gates."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence

from assistant_core.device import DeviceDriver
from assistant_core.llm import LLMAdapter, build_action_messages
from assistant_core.policy import PolicyGate
from assistant_core.schemas import (
    ActionProposal,
    MessageRecord,
    PolicyDecision,
    PolicyResult,
    RoutineRecord,
    StepRecord,
    TERMINAL_STATES,
    TaskPlan,
    TaskRecord,
    TaskState,
    parse_action_json,
)
from assistant_core.store import InMemoryTaskStore, TaskStore

ConfirmCallback = Callable[[ActionProposal, PolicyResult], Awaitable[bool]]


class TaskController:
    """Orchestrates task lifecycle without ever routing control commands through the LLM."""

    def __init__(
        self,
        *,
        policy: PolicyGate,
        llm: LLMAdapter,
        device: DeviceDriver,
        store: TaskStore | None = None,
        confirm_callback: ConfirmCallback | None = None,
    ) -> None:
        self.policy = policy
        self.llm = llm
        self.device = device
        self.store: TaskStore = store if store is not None else InMemoryTaskStore()
        self.confirm_callback = confirm_callback

        self._current_task_id: str | None = None
        self._state: TaskState = TaskState.IDLE
        self._generation: int = 0
        self._stop_requested: bool = False
        self._discard_requested: bool = False
        self._needs_fresh_screenshot: bool = False
        self._executed_steps: int = 0
        self._relevant_memory: tuple[str, ...] = ()
        self._explicit_memory_override: bool = False
        self._active_routine: RoutineRecord | None = None

        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._plan_task: asyncio.Task[TaskPlan] | None = None
        self._in_flight_llm_task: asyncio.Task[str] | None = None
        self._run_task: asyncio.Task[TaskRecord] | None = None

    @property
    def current_task_id(self) -> str | None:
        return self._current_task_id

    @property
    def state(self) -> TaskState:
        return self._state

    @property
    def executed_steps(self) -> int:
        return self._executed_steps

    @property
    def needs_fresh_screenshot(self) -> bool:
        return self._needs_fresh_screenshot

    def get_current_task(self) -> TaskRecord | None:
        if self._current_task_id is None:
            return None
        return self.store.get_task(self._current_task_id)

    def _log(self, task_id: str, role: str, content: str) -> None:
        if self._discard_requested:
            return
        self.store.add_message(
            MessageRecord(task_id=task_id, role=role, content=content)  # type: ignore[arg-type]
        )

    def _set_state(self, task_id: str, state: TaskState, end_reason: str = "") -> None:
        self._state = state
        if self._discard_requested:
            return
        record = self.store.get_task(task_id)
        if record is None:
            return
        record.state = state
        if end_reason:
            record.end_reason = end_reason
        self.store.update_task(record)

    def _assert_no_active_task(self) -> None:
        if self._current_task_id is not None and self._state not in TERMINAL_STATES | {
            TaskState.IDLE
        }:
            raise RuntimeError(
                f"Task {self._current_task_id} is active ({self._state.value}); stop or discard it first."
            )

    def _lookup_relevant_memory(self, goal: str, apps: Sequence[str]) -> tuple[str, ...]:
        getter = getattr(self.store, "get_relevant_memory", None)
        if not callable(getter):
            return ()
        facts = getter(goal, apps=apps, limit=5)
        return tuple(f.content for f in facts)

    async def submit_task(
        self,
        goal: str,
        *,
        relevant_memory: Sequence[str] | None = None,
    ) -> TaskRecord:
        """Create a task, check intake hard blocks, and propose a plan requiring approval."""
        self._assert_no_active_task()

        task_id = uuid.uuid4().hex
        self._current_task_id = task_id
        self._stop_requested = False
        self._discard_requested = False
        self._needs_fresh_screenshot = False
        self._executed_steps = 0
        self._generation += 1
        self._active_routine = None
        if relevant_memory is not None:
            self._relevant_memory = tuple(relevant_memory)
            self._explicit_memory_override = True
        else:
            self._relevant_memory = ()
            self._explicit_memory_override = False
        self._resume_event.set()

        record = TaskRecord(task_id=task_id, goal=goal, state=TaskState.IDLE)
        self.store.create_task(record)
        self._log(task_id, "user", goal)

        # Refuse financial / OTP tasks at intake before planning or capturing anything.
        intake = self.policy.check_intake(goal)
        if intake.decision != PolicyDecision.ALLOW:
            self._log(task_id, "policy", f"[{intake.rule}] {intake.reason}")
            self._set_state(task_id, TaskState.REFUSED, end_reason=intake.reason)
            return self.store.get_task(task_id)  # type: ignore[return-value]

        gen = self._generation
        plan_task = asyncio.create_task(
            self.llm.propose_plan(
                goal,
                sorted(self.policy.user_allowlist_apps),
                sorted(self.policy.user_allowlist_domains),
            )
        )
        self._plan_task = plan_task
        try:
            plan = await plan_task
        except asyncio.CancelledError:
            if self._discard_requested:
                return TaskRecord(task_id=task_id, goal=goal, state=TaskState.DISCARDED)
            self._set_state(task_id, TaskState.STOPPED, end_reason="Cancelled during planning.")
            return self.store.get_task(task_id)  # type: ignore[return-value]
        finally:
            if self._plan_task is plan_task:
                self._plan_task = None

        if self._discard_requested:
            return TaskRecord(task_id=task_id, goal=goal, state=TaskState.DISCARDED)
        if self._stop_requested or gen != self._generation:
            self._set_state(task_id, TaskState.STOPPED, end_reason="Stopped during planning.")
            return self.store.get_task(task_id)  # type: ignore[return-value]

        permitted_apps, rejected_apps = self.policy.filter_approved_apps(plan.allowed_apps)
        if rejected_apps:
            self._log(
                task_id,
                "policy",
                f"Removed disallowed/blocked apps from proposed plan: {rejected_apps}",
            )
        permitted_domains = [
            d
            for d in plan.allowed_domains
            if any(
                d == allowed or d.endswith(f".{allowed}")
                for allowed in self.policy.user_allowlist_domains
            )
        ]
        if len(permitted_domains) != len(plan.allowed_domains):
            self._log(
                task_id,
                "policy",
                "Removed un-allowlisted domains from proposed plan.",
            )

        sanitized_plan = TaskPlan(
            goal=plan.goal,
            allowed_apps=permitted_apps,
            allowed_domains=permitted_domains,
            planned_steps=plan.planned_steps,
        )
        record = self.store.get_task(task_id)
        assert record is not None
        record.plan = sanitized_plan
        record.state = TaskState.AWAITING_APPROVAL
        self.store.update_task(record)
        self._state = TaskState.AWAITING_APPROVAL
        self._log(
            task_id,
            "assistant",
            f"Proposed plan ready for approval: apps={permitted_apps}, steps={sanitized_plan.planned_steps}",
        )
        return self.store.get_task(task_id)  # type: ignore[return-value]

    async def submit_routine(self, routine: RoutineRecord) -> TaskRecord:
        """Prepare a saved routine for approval; every step is still verified against screen + policy."""
        self._assert_no_active_task()

        task_id = uuid.uuid4().hex
        self._current_task_id = task_id
        self._stop_requested = False
        self._discard_requested = False
        self._needs_fresh_screenshot = False
        self._executed_steps = 0
        self._generation += 1
        self._relevant_memory = ()
        self._explicit_memory_override = True
        self._active_routine = routine.model_copy(deep=True)
        self._resume_event.set()

        record = TaskRecord(task_id=task_id, goal=routine.goal, state=TaskState.IDLE)
        self.store.create_task(record)
        self._log(task_id, "user", f"Run routine '{routine.name}': {routine.goal}")

        intake = self.policy.check_intake(routine.goal)
        if intake.decision != PolicyDecision.ALLOW:
            self._active_routine = None
            self._log(task_id, "policy", f"[{intake.rule}] {intake.reason}")
            self._set_state(task_id, TaskState.REFUSED, end_reason=intake.reason)
            return self.store.get_task(task_id)  # type: ignore[return-value]

        permitted_apps, rejected_apps = self.policy.filter_approved_apps(routine.allowed_apps)
        if rejected_apps:
            self._log(
                task_id,
                "policy",
                f"Removed disallowed/blocked apps from routine: {rejected_apps}",
            )
        permitted_domains = [
            d
            for d in routine.allowed_domains
            if any(
                d == allowed or d.endswith(f".{allowed}")
                for allowed in self.policy.user_allowlist_domains
            )
        ]
        planned_steps = [
            f"{step.action.type} {step.action.target or ''}: {step.action.reason}".strip()
            for step in routine.steps
        ]
        plan = TaskPlan(
            goal=routine.goal,
            allowed_apps=permitted_apps,
            allowed_domains=permitted_domains,
            planned_steps=planned_steps,
        )
        record = self.store.get_task(task_id)
        assert record is not None
        record.plan = plan
        record.state = TaskState.AWAITING_APPROVAL
        self.store.update_task(record)
        self._state = TaskState.AWAITING_APPROVAL
        self._log(
            task_id,
            "assistant",
            f"Routine '{routine.name}' ready for approval: apps={permitted_apps}, steps={planned_steps}",
        )
        return self.store.get_task(task_id)  # type: ignore[return-value]

    def approve(
        self,
        *,
        approved_apps: Sequence[str] | None = None,
        approved_domains: Sequence[str] | None = None,
    ) -> asyncio.Task[TaskRecord]:
        """Explicitly approve the proposed plan and start the async execution loop."""
        if self._current_task_id is None or self._state != TaskState.AWAITING_APPROVAL:
            raise RuntimeError(f"Cannot approve task in state {self._state.value!r}")

        task_id = self._current_task_id
        record = self.store.get_task(task_id)
        assert record is not None and record.plan is not None

        raw_apps = list(approved_apps) if approved_apps is not None else record.plan.allowed_apps
        permitted_apps, rejected_apps = self.policy.filter_approved_apps(raw_apps)
        if rejected_apps:
            raise ValueError(
                f"Cannot approve blocked or un-allowlisted apps: {rejected_apps}"
            )

        raw_domains = (
            list(approved_domains) if approved_domains is not None else record.plan.allowed_domains
        )
        normalized_domains = [d.strip().lower().rstrip(".") for d in raw_domains if d.strip()]
        invalid_domains = [
            d
            for d in normalized_domains
            if not any(
                d == allowed or d.endswith(f".{allowed}")
                for allowed in self.policy.user_allowlist_domains
            )
        ]
        if invalid_domains:
            raise ValueError(
                f"Cannot approve domains outside user allowlist: {invalid_domains}"
            )

        record.approved_apps = permitted_apps
        record.approved_domains = normalized_domains
        record.state = TaskState.RUNNING
        self.store.update_task(record)

        if not self._explicit_memory_override:
            self._relevant_memory = self._lookup_relevant_memory(record.goal, permitted_apps)

        self._state = TaskState.RUNNING
        self._stop_requested = False
        self._discard_requested = False
        self._needs_fresh_screenshot = True
        self._generation += 1
        self._resume_event.set()
        self._log(
            task_id,
            "user",
            f"Approved plan (apps={permitted_apps}, domains={normalized_domains}).",
        )

        self._run_task = asyncio.create_task(self._run_loop(task_id))
        return self._run_task

    def pause(self) -> None:
        """Pause immediately and invalidate any in-flight model call (bypasses LLM)."""
        if self._current_task_id is None or self._state != TaskState.RUNNING:
            return
        self._generation += 1
        self._resume_event.clear()
        self._set_state(self._current_task_id, TaskState.PAUSED)
        self._log(self._current_task_id, "system", "Paused by user; dropping any in-flight action.")
        if self._in_flight_llm_task is not None and not self._in_flight_llm_task.done():
            self._in_flight_llm_task.cancel()

    def resume(self) -> None:
        """Resume from pause; forces a fresh foreground check + screenshot first (bypasses LLM)."""
        if self._current_task_id is None or self._state != TaskState.PAUSED:
            return
        self._generation += 1
        self._needs_fresh_screenshot = True
        self._set_state(self._current_task_id, TaskState.RUNNING)
        self._log(self._current_task_id, "system", "Resumed by user; fresh screenshot required.")
        self._resume_event.set()

    async def stop(self, reason: str = "Stopped by user") -> None:
        """Cancel immediately (including in-flight model call) and keep the task log."""
        if self._current_task_id is None:
            return
        task_id = self._current_task_id
        self._stop_requested = True
        self._generation += 1
        self._resume_event.set()

        if self._state not in TERMINAL_STATES:
            self._set_state(task_id, TaskState.STOPPED, end_reason=reason)
            self._log(task_id, "system", reason)

        await self._cancel_active_tasks()

    async def discard(self) -> None:
        """Cancel immediately and delete the task's plan, steps, and messages."""
        if self._current_task_id is None:
            return
        task_id = self._current_task_id
        self._discard_requested = True
        self._stop_requested = True
        self._generation += 1
        self._state = TaskState.DISCARDED
        self._resume_event.set()

        await self._cancel_active_tasks()
        self.store.delete_task_data(task_id)
        self._current_task_id = None
        self._active_routine = None

    async def _cancel_active_tasks(self) -> None:
        tasks: list[asyncio.Task[object]] = []
        for task in (self._plan_task, self._in_flight_llm_task, self._run_task):
            if task is not None and not task.done():
                task.cancel()
                tasks.append(task)  # type: ignore[arg-type]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._plan_task = None
        self._in_flight_llm_task = None
        self._run_task = None

    async def wait(self) -> TaskRecord | None:
        """Wait for the active run loop to finish."""
        if self._run_task is not None:
            await asyncio.gather(self._run_task, return_exceptions=True)
        return self.get_current_task()

    def _recent_history_lines(self, task_id: str, limit: int = 5) -> list[str]:
        steps = self.store.list_steps(task_id)[-limit:]
        lines: list[str] = []
        for s in steps:
            if s.action is None:
                continue
            status = "executed" if s.executed else "rejected"
            lines.append(
                f"step {s.step_number} ({status}): {s.action.type} target={s.action.target!r} reason={s.action.reason!r}"
            )
        return lines

    async def _run_loop(self, task_id: str) -> TaskRecord:
        try:
            while self._executed_steps < self.policy.max_steps:
                if self._stop_requested or self._discard_requested:
                    break

                if self._state == TaskState.PAUSED:
                    await self._resume_event.wait()
                    continue

                if self._state != TaskState.RUNNING:
                    break

                gen = self._generation
                record = self.store.get_task(task_id)
                if record is None:
                    break

                # 1. Check foreground app/URL/screen BEFORE taking a screenshot.
                context = await self.device.get_foreground_context()
                if self._stop_requested or self._discard_requested:
                    break
                if gen != self._generation or self._state != TaskState.RUNNING:
                    continue

                fg_result = self.policy.check_foreground(
                    context,
                    task_allowed_apps=record.approved_apps,
                    task_allowed_domains=record.approved_domains,
                )
                if fg_result.decision != PolicyDecision.ALLOW or not fg_result.capture_allowed:
                    self.store.add_step(
                        StepRecord(
                            task_id=task_id,
                            step_number=self._executed_steps + 1,
                            action=None,
                            policy_result=fg_result,
                            executed=False,
                            note="Blocked before screenshot",
                            screenshot_sequence_id=None,
                        )
                    )
                    self._log(task_id, "policy", f"[{fg_result.rule}] {fg_result.reason}")
                    target_state = (
                        TaskState.AWAITING_USER_INPUT
                        if fg_result.decision == PolicyDecision.ASK_USER
                        else TaskState.STOPPED
                    )
                    self._set_state(task_id, target_state, end_reason=fg_result.reason)
                    break

                # 2. Capture a fresh screenshot (always done on every loop & after resume).
                screenshot = await self.device.capture_screenshot()
                self._needs_fresh_screenshot = False
                if self._stop_requested or self._discard_requested:
                    break
                if gen != self._generation or self._state != TaskState.RUNNING:
                    continue

                # 3. Either verify the next routine step against the screen OR call the LLM.
                if self._active_routine is not None:
                    if self._executed_steps >= len(self._active_routine.steps):
                        raw_response = ActionProposal(
                            type="done",
                            target=None,
                            value=None,
                            reason=f"Routine '{self._active_routine.name}' completed all verified steps.",
                        ).model_dump_json()
                    else:
                        routine_step = self._active_routine.steps[self._executed_steps]
                        if (
                            routine_step.expected_app_id
                            and context.app_id.strip().lower()
                            != routine_step.expected_app_id.strip().lower()
                        ):
                            mismatch = PolicyResult(
                                decision=PolicyDecision.ASK_USER,
                                rule="routine_app_mismatch",
                                reason=(
                                    f"Routine expected app {routine_step.expected_app_id!r} "
                                    f"but foreground is {context.app_id!r}."
                                ),
                                capture_allowed=False,
                            )
                            self.store.add_step(
                                StepRecord(
                                    task_id=task_id,
                                    step_number=self._executed_steps + 1,
                                    action=routine_step.action,
                                    policy_result=mismatch,
                                    executed=False,
                                    note="Routine stopped: app mismatch",
                                    app_id=context.app_id,
                                    screenshot_sequence_id=screenshot.sequence_id,
                                )
                            )
                            self._log(task_id, "policy", f"[{mismatch.rule}] {mismatch.reason}")
                            self._set_state(
                                task_id, TaskState.AWAITING_USER_INPUT, end_reason=mismatch.reason
                            )
                            break
                        if routine_step.expected_target:
                            target_norm = routine_step.expected_target.strip().lower()
                            found_target = any(
                                el.label.strip().lower() == target_norm
                                for el in context.elements
                            )
                            if not found_target:
                                mismatch = PolicyResult(
                                    decision=PolicyDecision.ASK_USER,
                                    rule="routine_screen_mismatch",
                                    reason=(
                                        f"Routine expected element {routine_step.expected_target!r} "
                                        "on screen, but it was not found."
                                    ),
                                    capture_allowed=False,
                                )
                                self.store.add_step(
                                    StepRecord(
                                        task_id=task_id,
                                        step_number=self._executed_steps + 1,
                                        action=routine_step.action,
                                        policy_result=mismatch,
                                        executed=False,
                                        note="Routine stopped: target element missing",
                                        app_id=context.app_id,
                                        screenshot_sequence_id=screenshot.sequence_id,
                                    )
                                )
                                self._log(task_id, "policy", f"[{mismatch.rule}] {mismatch.reason}")
                                self._set_state(
                                    task_id,
                                    TaskState.AWAITING_USER_INPUT,
                                    end_reason=mismatch.reason,
                                )
                                break
                        raw_response = routine_step.action.model_dump_json()
                else:
                    sanitized_elements = self.policy.sanitize_elements_for_llm(context.elements)
                    messages = build_action_messages(
                        goal=record.goal,
                        allowed_apps=record.approved_apps,
                        allowed_domains=record.approved_domains,
                        step_number=self._executed_steps + 1,
                        max_steps=self.policy.max_steps,
                        context=context,
                        sanitized_elements=sanitized_elements,
                        screenshot=screenshot,
                        prompt_injection_notice=self.policy.config.prompt_injection_notice,
                        recent_history=self._recent_history_lines(task_id),
                        relevant_memory=self._relevant_memory,
                    )

                    # 4. Call the LLM inside a dedicated cancellable task.
                    llm_task = asyncio.create_task(self.llm.propose_action(messages))
                    self._in_flight_llm_task = llm_task
                    try:
                        raw_response = await llm_task
                    except asyncio.CancelledError:
                        if self._stop_requested or self._discard_requested:
                            break
                        # Cancelled due to Pause: drop stale thinking result and loop to pause waiter.
                        self.store.add_step(
                            StepRecord(
                                task_id=task_id,
                                step_number=self._executed_steps + 1,
                                action=None,
                                policy_result=None,
                                executed=False,
                                note="In-flight LLM call cancelled and dropped due to pause",
                                app_id=context.app_id,
                                screenshot_sequence_id=screenshot.sequence_id,
                            )
                        )
                        continue
                    finally:
                        if self._in_flight_llm_task is llm_task:
                            self._in_flight_llm_task = None

                # Guard against a model response that arrived right as Pause/Stop/Discard fired.
                if self._stop_requested or self._discard_requested:
                    break
                if gen != self._generation or self._state != TaskState.RUNNING:
                    self.store.add_step(
                        StepRecord(
                            task_id=task_id,
                            step_number=self._executed_steps + 1,
                            action=None,
                            policy_result=None,
                            executed=False,
                            note="Dropped stale LLM action after pause/state change",
                            screenshot_sequence_id=screenshot.sequence_id,
                        )
                    )
                    self._log(task_id, "system", "Dropped stale LLM action.")
                    continue

                # 5. Strictly validate JSON action schema.
                try:
                    proposal = parse_action_json(raw_response)
                except ValueError as exc:
                    reject = PolicyResult(
                        decision=PolicyDecision.DENY,
                        rule="invalid_action_schema",
                        reason=str(exc),
                        capture_allowed=False,
                    )
                    self.store.add_step(
                        StepRecord(
                            task_id=task_id,
                            step_number=self._executed_steps + 1,
                            action=None,
                            policy_result=reject,
                            executed=False,
                            note="Rejected invalid action JSON",
                            screenshot_sequence_id=screenshot.sequence_id,
                        )
                    )
                    self._log(task_id, "policy", f"[invalid_action_schema] {exc}")
                    self._set_state(task_id, TaskState.STOPPED, end_reason=str(exc))
                    break

                # 6. Validate proposed action against the deterministic policy gate.
                verdict = self.policy.check_action(
                    proposal,
                    context,
                    task_allowed_apps=record.approved_apps,
                    task_allowed_domains=record.approved_domains,
                )
                if verdict.decision == PolicyDecision.DENY:
                    self.store.add_step(
                        StepRecord(
                            task_id=task_id,
                            step_number=self._executed_steps + 1,
                            action=proposal,
                            policy_result=verdict,
                            executed=False,
                            note="Rejected by hard policy gate",
                            screenshot_sequence_id=screenshot.sequence_id,
                        )
                    )
                    self._log(task_id, "policy", f"[{verdict.rule}] {verdict.reason}")
                    self._set_state(task_id, TaskState.STOPPED, end_reason=verdict.reason)
                    break

                if verdict.decision == PolicyDecision.ASK_USER:
                    self.store.add_step(
                        StepRecord(
                            task_id=task_id,
                            step_number=self._executed_steps + 1,
                            action=proposal,
                            policy_result=verdict,
                            executed=False,
                            note="Outside approved scope; asking user",
                            screenshot_sequence_id=screenshot.sequence_id,
                        )
                    )
                    self._log(task_id, "policy", f"[{verdict.rule}] {verdict.reason}")
                    self._set_state(
                        task_id, TaskState.AWAITING_USER_INPUT, end_reason=verdict.reason
                    )
                    break

                if verdict.decision == PolicyDecision.REQUIRE_CONFIRMATION:
                    if self.confirm_callback is None:
                        self.store.add_step(
                            StepRecord(
                                task_id=task_id,
                                step_number=self._executed_steps + 1,
                                action=proposal,
                                policy_result=verdict,
                                executed=False,
                                note="Waiting for user confirmation",
                                screenshot_sequence_id=screenshot.sequence_id,
                            )
                        )
                        self._log(task_id, "policy", f"[{verdict.rule}] {verdict.reason}")
                        self._set_state(
                            task_id, TaskState.AWAITING_CONFIRMATION, end_reason=verdict.reason
                        )
                        break

                    self._set_state(task_id, TaskState.AWAITING_CONFIRMATION)
                    confirmed = await self.confirm_callback(proposal, verdict)
                    if self._stop_requested or self._discard_requested:
                        break
                    if gen != self._generation:
                        continue
                    if not confirmed:
                        self.store.add_step(
                            StepRecord(
                                task_id=task_id,
                                step_number=self._executed_steps + 1,
                                action=proposal,
                                policy_result=verdict,
                                executed=False,
                                note="Sensitive action declined by user",
                                screenshot_sequence_id=screenshot.sequence_id,
                            )
                        )
                        self._log(task_id, "user", f"Declined sensitive action: {proposal.target}")
                        self._set_state(
                            task_id,
                            TaskState.STOPPED,
                            end_reason=f"User declined sensitive action ({verdict.rule}).",
                        )
                        break
                    self._set_state(task_id, TaskState.RUNNING)

                # 7. Handle non-device control actions proposed by the LLM.
                if proposal.type == "done":
                    self.store.add_step(
                        StepRecord(
                            task_id=task_id,
                            step_number=self._executed_steps + 1,
                            action=proposal,
                            policy_result=verdict,
                            executed=False,
                            note="Task completed",
                            screenshot_sequence_id=screenshot.sequence_id,
                        )
                    )
                    self._log(task_id, "assistant", f"Done: {proposal.reason}")
                    self._set_state(task_id, TaskState.DONE, end_reason=proposal.reason)
                    break

                if proposal.type == "ask_user":
                    question = proposal.value or proposal.reason
                    self.store.add_step(
                        StepRecord(
                            task_id=task_id,
                            step_number=self._executed_steps + 1,
                            action=proposal,
                            policy_result=verdict,
                            executed=False,
                            note="Asked user for input",
                            screenshot_sequence_id=screenshot.sequence_id,
                        )
                    )
                    self._log(task_id, "assistant", f"Question: {question}")
                    self._set_state(task_id, TaskState.AWAITING_USER_INPUT, end_reason=question)
                    break

                # 8. Final race check right before executing on the device.
                if self._stop_requested or self._discard_requested:
                    break
                if gen != self._generation or self._state != TaskState.RUNNING:
                    continue

                self._executed_steps += 1
                exec_result = await self.device.execute_action(proposal)
                self.store.add_step(
                    StepRecord(
                        task_id=task_id,
                        step_number=self._executed_steps,
                        action=proposal,
                        policy_result=verdict,
                        executed=True,
                        execution_result=exec_result,
                        note="Executed",
                        app_id=context.app_id,
                        screenshot_sequence_id=screenshot.sequence_id,
                    )
                )
                if not exec_result.success:
                    self._set_state(task_id, TaskState.FAILED, end_reason=exec_result.message)
                    break
            else:
                if self._state == TaskState.RUNNING and not self._stop_requested:
                    reason = f"Reached maximum step limit ({self.policy.max_steps})."
                    self._log(task_id, "policy", reason)
                    self._set_state(task_id, TaskState.STOPPED, end_reason=reason)
        except asyncio.CancelledError:
            if not self._discard_requested and self._state not in TERMINAL_STATES:
                self._set_state(task_id, TaskState.STOPPED, end_reason="Task loop cancelled.")
        finally:
            self._active_routine = None
            if self._run_task is asyncio.current_task():
                self._run_task = None

        if self._discard_requested:
            return TaskRecord(task_id=task_id, goal="", state=TaskState.DISCARDED)
        final_record = self.store.get_task(task_id)
        assert final_record is not None
        return final_record
