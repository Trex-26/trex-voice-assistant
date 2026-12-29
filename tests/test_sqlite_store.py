"""Encrypted SQLCipher storage tests (tables, encryption at rest, CRUD, discard wipe)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from assistant_core.keystore import InMemorySecretStore, get_or_create_db_key
from assistant_core.schemas import (
    ActionProposal,
    ActionResult,
    MessageRecord,
    StepRecord,
    TaskPlan,
    TaskRecord,
    TaskState,
)
from assistant_core.sqlite_store import EncryptedSQLiteStore


def _make_store(tmp_path: Path) -> tuple[EncryptedSQLiteStore, Path, InMemorySecretStore]:
    db_path = tmp_path / "assistant.db"
    ks = InMemorySecretStore()
    store = EncryptedSQLiteStore(db_path, secret_store=ks)
    return store, db_path, ks


def test_creates_exact_required_tables(tmp_path: Path) -> None:
    store, _, _ = _make_store(tmp_path)
    try:
        assert store.list_tables() == ["memory", "messages", "routines", "steps", "tasks"]
    finally:
        store.close()


def test_database_is_encrypted_on_disk_and_rejects_wrong_key(tmp_path: Path) -> None:
    canary = "UNIQUE_CANARY_PLAINTEXT_SENTINEL_7391"
    store, db_path, ks = _make_store(tmp_path)
    store.add_memory_fact(canary, tags=["privacy"], approved=True)
    store.create_task(TaskRecord(task_id="t1", goal=f"Goal {canary}", state=TaskState.DONE))
    store.close()

    # Raw bytes on disk must NOT contain plaintext.
    raw = db_path.read_bytes()
    assert canary.encode("utf-8") not in raw
    assert b"SQLite format 3" not in raw

    # Plain sqlite3 must fail to read encrypted DB.
    plain = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(sqlite3.DatabaseError):
            plain.execute("SELECT * FROM memory;").fetchall()
    finally:
        plain.close()

    # Wrong SQLCipher key must fail immediately.
    with pytest.raises(ValueError, match="Failed to open encrypted"):
        EncryptedSQLiteStore(db_path, hex_key="0" * 64)

    # Re-opening with the keystore key succeeds and recovers the data.
    with EncryptedSQLiteStore(db_path, secret_store=ks) as reopened:
        assert reopened.list_memory()[0].content == canary
        task = reopened.get_task("t1")
        assert task is not None and canary in task.goal


def test_memory_requires_approval_blocks_secrets_and_supports_crud(tmp_path: Path) -> None:
    store, _, _ = _make_store(tmp_path)
    try:
        # Unapproved fact rejected
        with pytest.raises(PermissionError):
            store.add_memory_fact("I prefer dark mode", approved=False)

        # Secret facts rejected EVEN when approved
        with pytest.raises(ValueError, match="password"):
            store.add_memory_fact("My password is secret123", approved=True)
        with pytest.raises(ValueError, match="otp"):
            store.add_memory_fact("My OTP is 456789", approved=True)
        with pytest.raises(ValueError, match="pin"):
            store.add_memory_fact("My UPI PIN is 1234", approved=True)
        with pytest.raises(ValueError, match="card_number"):
            store.add_memory_fact("4111 1111 1111 1111", approved=True)
        with pytest.raises(ValueError, match="api_key"):
            store.add_memory_fact("note", tags=["sk-abcdefghijklmnopqrstuvwxyz123456"], approved=True)

        assert store.list_memory() == []

        # Approved safe fact: create, read, update, delete
        fact = store.add_memory_fact(
            "I prefer concise summaries", tags=["writing"], approved=True
        )
        assert fact.version == 1

        updated = store.update_memory(
            fact.memory_id, "I prefer concise bullet summaries", tags=["writing", "notes"]
        )
        assert updated.version == 2
        assert updated.tags == ["writing", "notes"]

        # Updating a fact to contain a secret is also blocked
        with pytest.raises(ValueError, match="pin"):
            store.update_memory(fact.memory_id, "My ATM PIN is 9876")
        assert store.get_memory(fact.memory_id).content == "I prefer concise bullet summaries"

        assert store.delete_memory(fact.memory_id) is True
        assert store.list_memory() == []
    finally:
        store.close()


def test_history_crud_and_discard_cascades_steps_and_messages(tmp_path: Path) -> None:
    store, _, _ = _make_store(tmp_path)
    try:
        plan = TaskPlan(
            goal="Write draft notes",
            allowed_apps=["notepad.exe"],
            planned_steps=["Open editor", "Type draft"],
        )
        store.create_task(
            TaskRecord(
                task_id="task-keep",
                goal="Write draft notes",
                state=TaskState.DONE,
                plan=plan,
                approved_apps=["notepad.exe"],
            )
        )
        store.add_message(MessageRecord(task_id="task-keep", role="user", content="Write draft notes"))
        store.add_message(MessageRecord(task_id="task-keep", role="assistant", content="Done"))
        store.add_step(
            StepRecord(
                task_id="task-keep",
                step_number=1,
                action=ActionProposal(type="tap", target="Editor", value=None, reason="Focus"),
                executed=True,
                execution_result=ActionResult(success=True),
                app_id="notepad.exe",
            )
        )

        # Search and delete single message
        assert len(store.search_tasks("draft")) == 1
        msgs = store.list_messages("task-keep")
        assert len(msgs) == 2 and msgs[0].id is not None
        assert store.delete_message(msgs[0].id) is True
        assert len(store.list_messages("task-keep")) == 1

        # Create another task and discard it (hard cascade delete)
        store.create_task(TaskRecord(task_id="task-drop", goal="Private task", state=TaskState.RUNNING))
        store.add_message(MessageRecord(task_id="task-drop", role="user", content="Private msg"))
        store.add_step(StepRecord(task_id="task-drop", step_number=1, note="step 1"))
        store.delete_task_data("task-drop")

        assert store.get_task("task-drop") is None
        assert store.list_steps("task-drop") == []
        assert store.list_messages("task-drop") == []
        assert store.get_task("task-keep") is not None
    finally:
        store.close()
