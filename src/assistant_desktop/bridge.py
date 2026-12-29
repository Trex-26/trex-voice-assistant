"""Thread-safe asyncio bridge connecting PySide6 UI & pynput hotkeys to TaskController."""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from assistant_core.controller import TaskController
from assistant_core.desktop_win import WindowsDesktopDriver
from assistant_core.fake_device import FakeDevice
from assistant_core.keystore import (
    OSKeyringStore,
    SecretStore,
    delete_api_key,
    get_api_key,
    set_api_key,
)
from assistant_core.llm import LLMAdapter, LiteLLMAdapter, MockLLMAdapter, ModelConfig
from assistant_core.policy import PolicyGate
from assistant_core.schemas import (
    ActionProposal,
    ForegroundContext,
    MemoryFact,
    PolicyResult,
    RoutineRecord,
    TaskRecord,
    TaskState,
    UIElement,
)
from assistant_core.sqlite_store import EncryptedSQLiteStore
from assistant_desktop.hardware import HardwareProfile, assess_model_fit, detect_hardware
from assistant_desktop.model_catalog import (
    DEFAULT_OLLAMA_BASE,
    ModelEntry,
    ModelTestResult,
    get_curated_phone_models,
    list_cloud_models,
    list_ollama_models,
    probe_model_connection,
    pull_ollama_model,
)


def default_db_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "PersonalComputerAssistant" / "assistant.db"
    return Path.home() / ".personal_computer_assistant" / "assistant.db"


class AsyncCoreBridge(QObject):
    """Owns a dedicated asyncio loop thread, encrypted SQLite store, and TaskController."""

    state_changed = Signal(str, str, int)  # state, end_reason, executed_steps
    task_updated = Signal(object)  # TaskRecord | None
    log_appended = Signal(str)
    data_changed = Signal()
    confirmation_requested = Signal(str, object, object)  # request_id, ActionProposal, PolicyResult
    models_loaded = Signal(str, list)  # provider, list[ModelEntry]
    ollama_pull_progress = Signal(str, int)  # status, percent
    ollama_pull_finished = Signal(bool, str)
    model_test_finished = Signal(object)  # ModelTestResult
    active_model_changed = Signal(object)  # ModelEntry
    error_occurred = Signal(str)

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        secret_store: SecretStore | None = None,
        hardware: HardwareProfile | None = None,
        llm_override: LLMAdapter | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.secret_store: SecretStore = secret_store if secret_store is not None else OSKeyringStore()
        self.hardware: HardwareProfile = hardware if hardware is not None else detect_hardware()
        self.db_path = db_path if db_path is not None else default_db_path()
        self._llm_override = llm_override

        self.store = EncryptedSQLiteStore(self.db_path, secret_store=self.secret_store)
        self.policy = PolicyGate(user_allowlist_apps=[], user_allowlist_domains=[])
        self.driver_mode = "fake"
        self._driver: Any = self._build_driver("fake")

        fits, fit_label, fit_detail = assess_model_fit(
            is_local=True,
            hardware=self.hardware,
            model_name="gemma4:e4b",
            param_size_str="e4b",
            target_device="desktop",
        )
        self.active_model = ModelEntry(
            model_id="ollama_chat/gemma4:e4b",
            display_name="gemma4:e4b (Default Local)",
            provider="ollama",
            is_local=True,
            supports_vision=True,
            supports_tools=True,
            fits_device=fits,
            fit_label=fit_label,
            fit_detail=fit_detail,
            selectable=fits,
            api_base=DEFAULT_OLLAMA_BASE,
            context_window=8192,
        )

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="assistant-asyncio", daemon=True)
        self._ready = threading.Event()
        self._pending_confirmations: dict[str, asyncio.Future[bool]] = {}
        self._pull_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._closing = False

        self.controller = TaskController(
            policy=self.policy,
            llm=self._build_llm(),
            device=self._driver,
            store=self.store,
            confirm_callback=self._confirm_callback,
        )

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()
        self._loop.close()

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()
            self._ready.wait(timeout=5.0)
            self._submit_coro(self._start_watcher())

    async def _start_watcher(self) -> None:
        if self._watch_task is None or self._watch_task.done():
            self._watch_task = asyncio.create_task(self._watch_controller())

    async def _watch_controller(self) -> None:
        last_state = ""
        last_steps = -1
        last_msg_count = 0
        last_task_id: str | None = None
        while not self._closing:
            await asyncio.sleep(0.15)
            tid = self.controller.current_task_id
            state = self.controller.state.value
            steps = self.controller.executed_steps
            rec = self.controller.get_current_task()
            end_reason = rec.end_reason if rec is not None else ""

            if tid != last_task_id or state != last_state or steps != last_steps:
                last_task_id = tid
                last_state = state
                last_steps = steps
                last_msg_count = 0 if tid is None else last_msg_count
                self.state_changed.emit(state, end_reason, steps)
                self.task_updated.emit(rec)
                self.data_changed.emit()

            if tid is not None:
                msgs = self.store.list_messages(tid)
                if len(msgs) > last_msg_count:
                    for msg in msgs[last_msg_count:]:
                        self.log_appended.emit(f"[{msg.role}] {msg.content}")
                    last_msg_count = len(msgs)

    def _submit_coro(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _build_driver(self, mode: str) -> Any:
        if mode == "desktop_dry_run":
            return WindowsDesktopDriver(policy_config=self.policy.config, dry_run=True)
        if mode == "desktop_live":
            return WindowsDesktopDriver(policy_config=self.policy.config, dry_run=False)
        return FakeDevice(
            ForegroundContext(
                app_id="notepad.exe",
                window_title="notes.txt - Notepad (FakeDevice)",
                elements=[UIElement(label="Document editor", role="textbox")],
            )
        )

    def _build_llm(self) -> LLMAdapter:
        if self._llm_override is not None:
            return self._llm_override
        api_key = None
        if not self.active_model.is_local:
            api_key = get_api_key(self.active_model.provider, self.secret_store)
        return LiteLLMAdapter(
            ModelConfig(
                model=self.active_model.model_id,
                api_base=self.active_model.api_base if self.active_model.is_local else None,
                context_window=self.active_model.context_window,
                api_key=api_key,
            )
        )

    async def _confirm_callback(self, action: ActionProposal, verdict: PolicyResult) -> bool:
        req_id = uuid.uuid4().hex
        fut: asyncio.Future[bool] = self._loop.create_future()
        self._pending_confirmations[req_id] = fut
        self.confirmation_requested.emit(req_id, action, verdict)
        try:
            return await fut
        finally:
            self._pending_confirmations.pop(req_id, None)

    def resolve_confirmation(self, request_id: str, approved: bool) -> None:
        def _resolve() -> None:
            fut = self._pending_confirmations.get(request_id)
            if fut is not None and not fut.done():
                fut.set_result(approved)

        if self._loop.is_running():
            self._loop.call_soon_threadsafe(_resolve)

    def _cancel_pending_confirmations(self) -> None:
        for fut in list(self._pending_confirmations.values()):
            if not fut.done():
                fut.cancel()
        self._pending_confirmations.clear()

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def set_allowlist(self, apps: Sequence[str], domains: Sequence[str]) -> None:
        self.policy = PolicyGate(
            config=self.policy.config,
            user_allowlist_apps=apps,
            user_allowlist_domains=domains,
        )
        self.controller.policy = self.policy
        self.log_appended.emit(
            f"[policy] Allowlist updated: apps={sorted(self.policy.user_allowlist_apps)}, "
            f"domains={sorted(self.policy.user_allowlist_domains)} "
            "(hard-blocked banking/UPI/wallet/trading/payment remain blocked)."
        )

    def set_driver_mode(self, mode: str) -> None:
        if mode not in {"fake", "desktop_dry_run", "desktop_live"}:
            raise ValueError(f"Unknown driver mode: {mode!r}")
        old = self._driver
        self.driver_mode = mode
        self._driver = self._build_driver(mode)
        self.controller.device = self._driver
        if hasattr(old, "close"):
            old.close()
        self.log_appended.emit(f"[system] Driver mode switched to {mode!r}.")

    def set_active_model(self, entry: ModelEntry) -> None:
        if not entry.selectable:
            raise ValueError(entry.disabled_reason or "Model is not selectable on this device.")
        self.active_model = entry
        self.controller.llm = self._build_llm()
        self.active_model_changed.emit(entry)
        self.log_appended.emit(
            f"[system] Active model: {entry.display_name} "
            f"({'Local' if entry.is_local else 'Cloud — receives screenshots'})"
        )

    # ------------------------------------------------------------------
    # Task controls (Pause / Resume / Stop / Discard bypass the LLM)
    # ------------------------------------------------------------------

    def submit_task(self, goal: str) -> None:
        async def _run() -> None:
            try:
                rec = await self.controller.submit_task(goal)
                self.task_updated.emit(rec)
                self.state_changed.emit(rec.state.value, rec.end_reason, self.controller.executed_steps)
                self.data_changed.emit()
            except Exception as exc:
                self.error_occurred.emit(str(exc))

        self._submit_coro(_run())

    def submit_routine(self, routine: RoutineRecord) -> None:
        async def _run() -> None:
            try:
                rec = await self.controller.submit_routine(routine)
                self.task_updated.emit(rec)
                self.state_changed.emit(rec.state.value, rec.end_reason, self.controller.executed_steps)
                self.data_changed.emit()
            except Exception as exc:
                self.error_occurred.emit(str(exc))

        self._submit_coro(_run())

    def approve_task(self) -> None:
        def _approve() -> None:
            try:
                self.controller.approve()
                self.state_changed.emit(
                    self.controller.state.value, "", self.controller.executed_steps
                )
            except Exception as exc:
                self.error_occurred.emit(str(exc))

        self._loop.call_soon_threadsafe(_approve)

    def pause_task(self) -> None:
        self._loop.call_soon_threadsafe(self.controller.pause)

    def resume_task(self) -> None:
        self._loop.call_soon_threadsafe(self.controller.resume)

    def stop_task(self, reason: str = "Stopped by user") -> None:
        async def _stop() -> None:
            self._cancel_pending_confirmations()
            await self.controller.stop(reason)
            rec = self.controller.get_current_task()
            self.task_updated.emit(rec)
            self.state_changed.emit(
                self.controller.state.value,
                rec.end_reason if rec else reason,
                self.controller.executed_steps,
            )
            self.data_changed.emit()

        self._submit_coro(_stop())

    def discard_task(self) -> None:
        async def _discard() -> None:
            self._cancel_pending_confirmations()
            await self.controller.discard()
            self.task_updated.emit(None)
            self.state_changed.emit(TaskState.DISCARDED.value, "Discarded", 0)
            self.data_changed.emit()

        self._submit_coro(_discard())

    # ------------------------------------------------------------------
    # Model picker operations
    # ------------------------------------------------------------------

    def refresh_ollama_models(self, api_base: str = DEFAULT_OLLAMA_BASE) -> None:
        async def _load() -> None:
            try:
                entries = await list_ollama_models(self.hardware, api_base=api_base)
                self.models_loaded.emit("ollama", entries)
            except Exception as exc:
                self.error_occurred.emit(f"Ollama /api/tags failed: {exc}")
                self.models_loaded.emit("ollama", [])

        self._submit_coro(_load())

    def load_phone_models(self) -> None:
        self.models_loaded.emit("phone_litertlm", get_curated_phone_models())

    def load_cloud_models(self, provider: str) -> None:
        async def _load() -> None:
            try:
                entries = await list_cloud_models(provider, secret_store=self.secret_store)
                self.models_loaded.emit(provider, entries)
            except Exception as exc:
                self.error_occurred.emit(f"Failed to list {provider} models: {exc}")
                self.models_loaded.emit(provider, [])

        self._submit_coro(_load())

    def start_ollama_pull(self, model_name: str, api_base: str = DEFAULT_OLLAMA_BASE) -> None:
        async def _pull() -> None:
            if self._pull_task is not None and not self._pull_task.done():
                self.error_occurred.emit("Another Ollama download is already running.")
                return

            async def _runner() -> None:
                await pull_ollama_model(
                    model_name,
                    lambda status, pct: self.ollama_pull_progress.emit(status, pct),
                    api_base=api_base,
                )

            task = asyncio.create_task(_runner())
            self._pull_task = task
            try:
                await task
                self.ollama_pull_finished.emit(True, f"Pulled {model_name!r} successfully.")
            except asyncio.CancelledError:
                self.ollama_pull_finished.emit(False, f"Cancelled download of {model_name!r}.")
            except Exception as exc:
                self.ollama_pull_finished.emit(False, f"Pull failed: {exc}")
            finally:
                if self._pull_task is task:
                    self._pull_task = None

        self._submit_coro(_pull())

    def cancel_ollama_pull(self) -> None:
        def _cancel() -> None:
            if self._pull_task is not None and not self._pull_task.done():
                self._pull_task.cancel()

        self._loop.call_soon_threadsafe(_cancel)

    def run_model_test(self, entry: ModelEntry) -> None:
        async def _test() -> None:
            result = await probe_model_connection(
                entry,
                secret_store=self.secret_store,
                adapter_override=self._llm_override,
            )
            self.model_test_finished.emit(result)

        self._submit_coro(_test())

    def save_provider_key(self, provider: str, key: str) -> None:
        set_api_key(provider, key, self.secret_store)

    def delete_provider_key(self, provider: str) -> None:
        delete_api_key(provider, self.secret_store)

    def has_provider_key(self, provider: str) -> bool:
        return get_api_key(provider, self.secret_store) is not None

    # ------------------------------------------------------------------
    # Synchronous thread-safe CRUD helpers (SQLCipher store has RLock)
    # ------------------------------------------------------------------

    def list_memory(self) -> list[MemoryFact]:
        return self.store.list_memory()

    def add_memory(self, content: str, tags: Sequence[str], *, approved: bool) -> MemoryFact:
        fact = self.store.add_memory_fact(content, tags=tags, approved=approved)
        self.data_changed.emit()
        return fact

    def update_memory(self, memory_id: str, content: str, tags: Sequence[str]) -> MemoryFact:
        fact = self.store.update_memory(memory_id, content, tags=tags)
        self.data_changed.emit()
        return fact

    def delete_memory(self, memory_id: str) -> bool:
        ok = self.store.delete_memory(memory_id)
        self.data_changed.emit()
        return ok

    def list_tasks(self, query: str = "") -> list[TaskRecord]:
        return self.store.search_tasks(query) if query.strip() else self.store.list_tasks()

    def delete_task(self, task_id: str) -> None:
        self.store.delete_task_data(task_id)
        self.data_changed.emit()

    def save_task_as_routine(self, task_id: str, name: str) -> RoutineRecord:
        routine = self.store.save_task_as_routine(task_id, name=name)
        self.data_changed.emit()
        return routine

    def list_routines(self) -> list[RoutineRecord]:
        return self.store.list_routines()

    def rename_routine(self, routine_id: str, name: str) -> RoutineRecord:
        routine = self.store.update_routine_name(routine_id, name)
        self.data_changed.emit()
        return routine

    def delete_routine(self, routine_id: str) -> bool:
        ok = self.store.delete_routine(routine_id)
        self.data_changed.emit()
        return ok

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._loop.is_running():
            async def _cleanup() -> None:
                self._cancel_pending_confirmations()
                if self._pull_task is not None and not self._pull_task.done():
                    self._pull_task.cancel()
                if self._watch_task is not None and not self._watch_task.done():
                    self._watch_task.cancel()
                await self.controller.stop("Application closing")

            fut = self._submit_coro(_cleanup())
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=3.0)
        if hasattr(self._driver, "close"):
            self._driver.close()
        self.store.close()
