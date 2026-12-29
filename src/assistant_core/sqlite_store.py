"""Encrypted SQLCipher storage for messages, tasks, steps, memory, and routines."""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal

from sqlcipher3 import dbapi2 as sqlcipher

from assistant_core.keystore import SecretStore, get_or_create_db_key
from assistant_core.memory_guard import detect_secret, rank_relevant_memory
from assistant_core.schemas import (
    ActionProposal,
    ActionResult,
    MemoryFact,
    MessageRecord,
    PolicyResult,
    RoutineRecord,
    RoutineStep,
    StepRecord,
    TaskPlan,
    TaskRecord,
    TaskState,
    utc_now,
)

_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    goal TEXT NOT NULL,
    state TEXT NOT NULL,
    plan_json TEXT,
    approved_apps_json TEXT NOT NULL DEFAULT '[]',
    approved_domains_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    end_reason TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    source_device TEXT NOT NULL DEFAULT 'desktop'
);

CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    step_number INTEGER NOT NULL,
    action_json TEXT,
    policy_result_json TEXT,
    executed INTEGER NOT NULL DEFAULT 0,
    execution_result_json TEXT,
    note TEXT NOT NULL DEFAULT '',
    app_id TEXT,
    screenshot_sequence_id INTEGER,
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory (
    memory_id TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'user',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    source_device TEXT NOT NULL DEFAULT 'desktop'
);

CREATE TABLE IF NOT EXISTS routines (
    routine_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    goal TEXT NOT NULL,
    allowed_apps_json TEXT NOT NULL DEFAULT '[]',
    allowed_domains_json TEXT NOT NULL DEFAULT '[]',
    steps_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    source_device TEXT NOT NULL DEFAULT 'desktop'
);

CREATE INDEX IF NOT EXISTS idx_steps_task_id ON steps(task_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_task_id ON messages(task_id, id);
CREATE INDEX IF NOT EXISTS idx_tasks_updated_at ON tasks(updated_at DESC);
"""


def _dt_to_iso(dt: datetime) -> str:
    return dt.isoformat()


def _iso_to_dt(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


def _check_no_secrets(content: str, tags: Iterable[str] = ()) -> None:
    kind = detect_secret(content)
    if kind is not None:
        raise ValueError(
            f"Refused to store sensitive secret ({kind}) in memory. "
            "Passwords, OTPs, PINs, card numbers, and API keys are never saved."
        )
    for tag in tags:
        tag_kind = detect_secret(tag)
        if tag_kind is not None:
            raise ValueError(
                f"Refused to store sensitive secret ({tag_kind}) in memory tag."
            )


class EncryptedSQLiteStore:
    """SQLCipher-encrypted SQLite store (key retrieved from OS keystore).

    Tables: messages, tasks, steps, memory, routines.
    Thread-safe via an internal RLock.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        hex_key: str | None = None,
        secret_store: SecretStore | None = None,
        source_device: str = "desktop",
    ) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.source_device = source_device
        self._lock = threading.RLock()

        resolved_key = hex_key if hex_key is not None else get_or_create_db_key(secret_store)
        if not _HEX_KEY_RE.fullmatch(resolved_key):
            raise ValueError("SQLCipher hex key must be exactly 64 hexadecimal characters (256-bit).")

        self._conn = sqlcipher.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlcipher.Row
        try:
            # Raw 256-bit key avoids slow passphrase KDF overhead while using full AES-256 SQLCipher.
            self._conn.execute(f"PRAGMA key = \"x'{resolved_key.lower()}'\";")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA secure_delete = ON;")
            if str(db_path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode = DELETE;")
                self._conn.execute("PRAGMA synchronous = FULL;")
            # Verify decryption succeeds immediately (fails fast if wrong key or corrupt DB).
            self._conn.execute("SELECT count(*) FROM sqlite_master;").fetchone()
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.execute("PRAGMA user_version = 1;")
            self._conn.commit()
        except Exception as exc:
            self._conn.close()
            raise ValueError(
                "Failed to open encrypted SQLite database (wrong key or corrupt file)."
            ) from exc

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> EncryptedSQLiteStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def list_tables(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;"
            ).fetchall()
            return [str(r["name"]) for r in rows]

    # ------------------------------------------------------------------
    # TaskStore protocol methods (tasks, steps, messages)
    # ------------------------------------------------------------------

    def create_task(self, record: TaskRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tasks (
                    task_id, goal, state, plan_json, approved_apps_json,
                    approved_domains_json, created_at, updated_at, end_reason,
                    version, source_device
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.task_id,
                    record.goal,
                    record.state.value,
                    record.plan.model_dump_json() if record.plan is not None else None,
                    json.dumps(record.approved_apps),
                    json.dumps(record.approved_domains),
                    _dt_to_iso(record.created_at),
                    _dt_to_iso(record.updated_at),
                    record.end_reason,
                    record.version,
                    record.source_device or self.source_device,
                ),
            )
            self._conn.commit()

    def _row_to_task(self, row: sqlcipher.Row) -> TaskRecord:
        plan_json = row["plan_json"]
        return TaskRecord(
            task_id=row["task_id"],
            goal=row["goal"],
            state=TaskState(row["state"]),
            plan=TaskPlan.model_validate_json(plan_json) if plan_json else None,
            approved_apps=json.loads(row["approved_apps_json"]),
            approved_domains=json.loads(row["approved_domains_json"]),
            created_at=_iso_to_dt(row["created_at"]),
            updated_at=_iso_to_dt(row["updated_at"]),
            end_reason=row["end_reason"],
            version=int(row["version"]),
            source_device=row["source_device"],
        )

    def get_task(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?;", (task_id,)
            ).fetchone()
            return self._row_to_task(row) if row is not None else None

    def update_task(self, record: TaskRecord) -> None:
        now = utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE tasks
                SET goal = ?, state = ?, plan_json = ?,
                    approved_apps_json = ?, approved_domains_json = ?,
                    updated_at = ?, end_reason = ?, version = version + 1,
                    source_device = ?
                WHERE task_id = ?;
                """,
                (
                    record.goal,
                    record.state.value,
                    record.plan.model_dump_json() if record.plan is not None else None,
                    json.dumps(record.approved_apps),
                    json.dumps(record.approved_domains),
                    _dt_to_iso(now),
                    record.end_reason,
                    record.source_device or self.source_device,
                    record.task_id,
                ),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Task {record.task_id!r} not found.")
            self._conn.commit()

    def list_tasks(
        self,
        *,
        limit: int = 100,
        state: TaskState | None = None,
    ) -> list[TaskRecord]:
        with self._lock:
            if state is not None:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE state = ? ORDER BY updated_at DESC LIMIT ?;",
                    (state.value, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tasks ORDER BY updated_at DESC LIMIT ?;",
                    (limit,),
                ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def search_tasks(self, query: str, *, limit: int = 50) -> list[TaskRecord]:
        needle = f"%{query.strip()}%"
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE goal LIKE ? OR end_reason LIKE ? ORDER BY updated_at DESC LIMIT ?;",
                (needle, needle, limit),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def add_step(self, step: StepRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO steps (
                    task_id, step_number, action_json, policy_result_json,
                    executed, execution_result_json, note, app_id,
                    screenshot_sequence_id, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    step.task_id,
                    step.step_number,
                    step.action.model_dump_json() if step.action is not None else None,
                    step.policy_result.model_dump_json() if step.policy_result is not None else None,
                    1 if step.executed else 0,
                    step.execution_result.model_dump_json() if step.execution_result is not None else None,
                    step.note,
                    step.app_id,
                    step.screenshot_sequence_id,
                    _dt_to_iso(step.timestamp),
                ),
            )
            self._conn.commit()

    def list_steps(self, task_id: str) -> list[StepRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM steps WHERE task_id = ? ORDER BY id ASC;", (task_id,)
            ).fetchall()
            result: list[StepRecord] = []
            for r in rows:
                result.append(
                    StepRecord(
                        id=int(r["id"]),
                        task_id=r["task_id"],
                        step_number=int(r["step_number"]),
                        action=ActionProposal.model_validate_json(r["action_json"])
                        if r["action_json"]
                        else None,
                        policy_result=PolicyResult.model_validate_json(r["policy_result_json"])
                        if r["policy_result_json"]
                        else None,
                        executed=bool(r["executed"]),
                        execution_result=ActionResult.model_validate_json(r["execution_result_json"])
                        if r["execution_result_json"]
                        else None,
                        note=r["note"],
                        app_id=r["app_id"],
                        screenshot_sequence_id=r["screenshot_sequence_id"],
                        timestamp=_iso_to_dt(r["timestamp"]),
                    )
                )
            return result

    def add_message(self, message: MessageRecord) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO messages (task_id, role, content, timestamp) VALUES (?, ?, ?, ?);",
                (message.task_id, message.role, message.content, _dt_to_iso(message.timestamp)),
            )
            self._conn.commit()

    def list_messages(self, task_id: str) -> list[MessageRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE task_id = ? ORDER BY id ASC;", (task_id,)
            ).fetchall()
            return [
                MessageRecord(
                    id=int(r["id"]),
                    task_id=r["task_id"],
                    role=r["role"],
                    content=r["content"],
                    timestamp=_iso_to_dt(r["timestamp"]),
                )
                for r in rows
            ]

    def delete_message(self, message_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM messages WHERE id = ?;", (message_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def delete_task_data(self, task_id: str) -> None:
        """Hard-delete a task's plan, steps, and messages (cascades + secure_delete zeroes pages)."""
        with self._lock:
            self._conn.execute("DELETE FROM tasks WHERE task_id = ?;", (task_id,))
            self._conn.commit()

    # ------------------------------------------------------------------
    # Memory CRUD (explicit approval + secret blocking + relevance lookup)
    # ------------------------------------------------------------------

    def add_memory_fact(
        self,
        content: str,
        *,
        tags: Sequence[str] = (),
        approved: bool = False,
        source: Literal["user", "approved_suggestion"] = "user",
        memory_id: str | None = None,
    ) -> MemoryFact:
        """Save a user fact ONLY when explicitly stated or approved, and never secrets."""
        if not approved:
            raise PermissionError(
                "Memory facts can only be saved when the user states or explicitly approves them."
            )
        cleaned_content = (content or "").strip()
        if not cleaned_content:
            raise ValueError("Memory fact content cannot be empty.")
        cleaned_tags = [t.strip().lower() for t in tags if t and t.strip()]
        _check_no_secrets(cleaned_content, cleaned_tags)

        now = utc_now()
        fact = MemoryFact(
            memory_id=memory_id or uuid.uuid4().hex,
            content=cleaned_content,
            tags=cleaned_tags,
            source=source,
            created_at=now,
            updated_at=now,
            version=1,
            source_device=self.source_device,
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO memory (
                    memory_id, content, tags_json, source, created_at,
                    updated_at, version, source_device
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    fact.memory_id,
                    fact.content,
                    json.dumps(fact.tags),
                    fact.source,
                    _dt_to_iso(fact.created_at),
                    _dt_to_iso(fact.updated_at),
                    fact.version,
                    fact.source_device,
                ),
            )
            self._conn.commit()
        return fact

    def _row_to_memory(self, row: sqlcipher.Row) -> MemoryFact:
        return MemoryFact(
            memory_id=row["memory_id"],
            content=row["content"],
            tags=json.loads(row["tags_json"]),
            source=row["source"],
            created_at=_iso_to_dt(row["created_at"]),
            updated_at=_iso_to_dt(row["updated_at"]),
            version=int(row["version"]),
            source_device=row["source_device"],
        )

    def get_memory(self, memory_id: str) -> MemoryFact | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM memory WHERE memory_id = ?;", (memory_id,)
            ).fetchone()
            return self._row_to_memory(row) if row is not None else None

    def list_memory(self) -> list[MemoryFact]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memory ORDER BY updated_at DESC;"
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]

    def update_memory(
        self,
        memory_id: str,
        content: str,
        *,
        tags: Sequence[str] | None = None,
    ) -> MemoryFact:
        cleaned_content = (content or "").strip()
        if not cleaned_content:
            raise ValueError("Memory fact content cannot be empty.")
        with self._lock:
            existing = self.get_memory(memory_id)
            if existing is None:
                raise KeyError(f"Memory fact {memory_id!r} not found.")
            cleaned_tags = (
                [t.strip().lower() for t in tags if t and t.strip()]
                if tags is not None
                else existing.tags
            )
            _check_no_secrets(cleaned_content, cleaned_tags)
            now = utc_now()
            self._conn.execute(
                """
                UPDATE memory
                SET content = ?, tags_json = ?, updated_at = ?, version = version + 1,
                    source_device = ?
                WHERE memory_id = ?;
                """,
                (
                    cleaned_content,
                    json.dumps(cleaned_tags),
                    _dt_to_iso(now),
                    self.source_device,
                    memory_id,
                ),
            )
            self._conn.commit()
            updated = self.get_memory(memory_id)
            assert updated is not None
            return updated

    def delete_memory(self, memory_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM memory WHERE memory_id = ?;", (memory_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def get_relevant_memory(
        self,
        goal: str,
        *,
        apps: Iterable[str] = (),
        limit: int = 5,
    ) -> list[MemoryFact]:
        return rank_relevant_memory(goal, self.list_memory(), apps=apps, limit=limit)

    # ------------------------------------------------------------------
    # Routines CRUD (saved from successful tasks only; re-verified on replay)
    # ------------------------------------------------------------------

    def save_routine(self, routine: RoutineRecord) -> RoutineRecord:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO routines (
                    routine_id, name, goal, allowed_apps_json, allowed_domains_json,
                    steps_json, created_at, updated_at, version, source_device
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    routine.routine_id,
                    routine.name,
                    routine.goal,
                    json.dumps(routine.allowed_apps),
                    json.dumps(routine.allowed_domains),
                    json.dumps([s.model_dump(mode="json") for s in routine.steps]),
                    _dt_to_iso(routine.created_at),
                    _dt_to_iso(routine.updated_at),
                    routine.version,
                    routine.source_device or self.source_device,
                ),
            )
            self._conn.commit()
        return routine.model_copy(deep=True)

    def save_task_as_routine(self, task_id: str, *, name: str) -> RoutineRecord:
        """Save a successfully completed task as a reusable routine."""
        cleaned_name = (name or "").strip()
        if not cleaned_name:
            raise ValueError("Routine name cannot be empty.")
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(f"Task {task_id!r} not found.")
        if task.state != TaskState.DONE:
            raise ValueError(
                f"Only completed (done) tasks can be saved as routines; got {task.state.value!r}."
            )
        executed_steps = [
            s for s in self.list_steps(task_id) if s.executed and s.action is not None
        ]
        if not executed_steps:
            raise ValueError("Task has no executed steps to save as a routine.")

        routine_steps: list[RoutineStep] = []
        for idx, step in enumerate(executed_steps, start=1):
            assert step.action is not None
            if step.action.value is not None and detect_secret(step.action.value) is not None:
                raise ValueError(
                    "Refused to save routine containing a secret-like input value."
                )
            expected_target = (
                step.action.target if step.action.type in {"tap", "type"} else None
            )
            routine_steps.append(
                RoutineStep(
                    step_number=idx,
                    action=step.action,
                    expected_app_id=step.app_id,
                    expected_target=expected_target,
                )
            )

        now = utc_now()
        routine = RoutineRecord(
            routine_id=uuid.uuid4().hex,
            name=cleaned_name,
            goal=task.goal,
            allowed_apps=list(task.approved_apps),
            allowed_domains=list(task.approved_domains),
            steps=routine_steps,
            created_at=now,
            updated_at=now,
            version=1,
            source_device=self.source_device,
        )
        return self.save_routine(routine)

    def _row_to_routine(self, row: sqlcipher.Row) -> RoutineRecord:
        raw_steps = json.loads(row["steps_json"])
        return RoutineRecord(
            routine_id=row["routine_id"],
            name=row["name"],
            goal=row["goal"],
            allowed_apps=json.loads(row["allowed_apps_json"]),
            allowed_domains=json.loads(row["allowed_domains_json"]),
            steps=[RoutineStep.model_validate(s) for s in raw_steps],
            created_at=_iso_to_dt(row["created_at"]),
            updated_at=_iso_to_dt(row["updated_at"]),
            version=int(row["version"]),
            source_device=row["source_device"],
        )

    def get_routine(self, routine_id: str) -> RoutineRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM routines WHERE routine_id = ?;", (routine_id,)
            ).fetchone()
            return self._row_to_routine(row) if row is not None else None

    def list_routines(self) -> list[RoutineRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM routines ORDER BY updated_at DESC;"
            ).fetchall()
            return [self._row_to_routine(r) for r in rows]

    def update_routine_name(self, routine_id: str, name: str) -> RoutineRecord:
        cleaned_name = (name or "").strip()
        if not cleaned_name:
            raise ValueError("Routine name cannot be empty.")
        now = utc_now()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE routines SET name = ?, updated_at = ?, version = version + 1 WHERE routine_id = ?;",
                (cleaned_name, _dt_to_iso(now), routine_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Routine {routine_id!r} not found.")
            self._conn.commit()
            updated = self.get_routine(routine_id)
            assert updated is not None
            return updated

    def delete_routine(self, routine_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM routines WHERE routine_id = ?;", (routine_id,))
            self._conn.commit()
            return cur.rowcount > 0
