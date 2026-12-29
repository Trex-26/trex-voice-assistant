"""Task storage interface and Phase 1 in-memory implementation."""

from __future__ import annotations

from typing import Protocol

from assistant_core.schemas import MessageRecord, StepRecord, TaskRecord, TaskState, utc_now


class TaskStore(Protocol):
    def create_task(self, record: TaskRecord) -> None: ...
    def get_task(self, task_id: str) -> TaskRecord | None: ...
    def update_task(self, record: TaskRecord) -> None: ...
    def add_step(self, step: StepRecord) -> None: ...
    def list_steps(self, task_id: str) -> list[StepRecord]: ...
    def add_message(self, message: MessageRecord) -> None: ...
    def list_messages(self, task_id: str) -> list[MessageRecord]: ...
    def delete_task_data(self, task_id: str) -> None: ...


class InMemoryTaskStore:
    """In-memory store used in Phase 1; replaced by encrypted SQLite in Phase 2."""

    def __init__(self) -> None:
        self._tasks: dict[str, TaskRecord] = {}
        self._steps: dict[str, list[StepRecord]] = {}
        self._messages: dict[str, list[MessageRecord]] = {}

    def create_task(self, record: TaskRecord) -> None:
        self._tasks[record.task_id] = record.model_copy(deep=True)
        self._steps[record.task_id] = []
        self._messages[record.task_id] = []

    def get_task(self, task_id: str) -> TaskRecord | None:
        record = self._tasks.get(task_id)
        return record.model_copy(deep=True) if record is not None else None

    def update_task(self, record: TaskRecord) -> None:
        record = record.model_copy(deep=True)
        record.updated_at = utc_now()
        self._tasks[record.task_id] = record

    def set_state(self, task_id: str, state: TaskState, end_reason: str = "") -> None:
        record = self._tasks.get(task_id)
        if record is None:
            return
        record.state = state
        if end_reason:
            record.end_reason = end_reason
        record.updated_at = utc_now()

    def add_step(self, step: StepRecord) -> None:
        self._steps.setdefault(step.task_id, []).append(step.model_copy(deep=True))

    def list_steps(self, task_id: str) -> list[StepRecord]:
        return [s.model_copy(deep=True) for s in self._steps.get(task_id, [])]

    def add_message(self, message: MessageRecord) -> None:
        self._messages.setdefault(message.task_id, []).append(message.model_copy(deep=True))

    def list_messages(self, task_id: str) -> list[MessageRecord]:
        return [m.model_copy(deep=True) for m in self._messages.get(task_id, [])]

    def delete_task_data(self, task_id: str) -> None:
        """Delete the task's plan, steps, and messages (used by Discard)."""
        self._tasks.pop(task_id, None)
        self._steps.pop(task_id, None)
        self._messages.pop(task_id, None)
