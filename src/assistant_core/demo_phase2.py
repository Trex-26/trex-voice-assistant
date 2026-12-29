"""Runnable Phase 2 demo: encrypted SQLCipher DB, keystore, memory guard, and routines."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from assistant_core.controller import TaskController
from assistant_core.fake_device import FakeDevice
from assistant_core.keystore import InMemorySecretStore
from assistant_core.llm import MockLLMAdapter
from assistant_core.policy import PolicyGate
from assistant_core.schemas import ActionProposal, ForegroundContext, UIElement
from assistant_core.sqlite_store import EncryptedSQLiteStore


async def _run_demo() -> None:
    print("=== Phase 2 Storage & Memory Demo (SQLCipher + Keystore) ===\n")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "assistant_demo.db"
        secret_store = InMemorySecretStore()

        with EncryptedSQLiteStore(db_path, secret_store=secret_store) as store:
            print(f"[1] Encrypted tables created: {store.list_tables()}")

            # Memory approval + secret blocker
            fact = store.add_memory_fact(
                "Format meeting notes as concise bullet points.",
                tags=["notepad", "meeting"],
                approved=True,
            )
            store.add_memory_fact(
                "My favorite color is blue.",
                tags=["preferences"],
                approved=True,
            )
            try:
                store.add_memory_fact("My UPI PIN is 4321", approved=True)
            except ValueError as exc:
                print(f"[2] Secret rejected from memory: {exc}")

            # Verify plaintext is absent on disk
            raw = db_path.read_bytes()
            leaked = b"bullet points" in raw
            print(f"[3] Plaintext found in DB file on disk? {leaked} (size={len(raw)} bytes)")

            # Run a task; controller automatically passes only relevant memory
            policy = PolicyGate(user_allowlist_apps=["notepad.exe"])
            device = FakeDevice(
                ForegroundContext(
                    app_id="notepad.exe",
                    window_title="notes.txt - Notepad",
                    elements=[UIElement(label="Document editor", role="textbox")],
                )
            )
            llm = MockLLMAdapter(
                responses=[
                    ActionProposal(
                        type="type",
                        target="Document editor",
                        value="- Phase 2 done",
                        reason="Write meeting note",
                    ),
                    ActionProposal(type="done", target=None, value=None, reason="Saved note"),
                ]
            )
            controller = TaskController(policy=policy, llm=llm, device=device, store=store)
            rec = await controller.submit_task("Write meeting notes in Notepad")
            controller.approve()
            final = await controller.wait()
            sent = llm.received_messages[0][1]["content"][0]["text"]
            print(
                f"[4] Task state={final.state.value} | relevant memory injected? "
                f"{'bullet points' in sent} | irrelevant excluded? {'blue' not in sent}"
            )

            # Save successful task as a routine and replay with screen + policy verification
            routine = store.save_task_as_routine(rec.task_id, name="Write meeting bullet")
            replay_device = FakeDevice(
                ForegroundContext(
                    app_id="notepad.exe",
                    window_title="notes.txt - Notepad",
                    elements=[UIElement(label="Document editor", role="textbox")],
                )
            )
            replay_ctrl = TaskController(
                policy=policy, llm=MockLLMAdapter(), device=replay_device, store=store
            )
            await replay_ctrl.submit_routine(routine)
            replay_ctrl.approve()
            r_final = await replay_ctrl.wait()
            print(
                f"[5] Routine replay '{routine.name}': state={r_final.state.value}, "
                f"executed={len(replay_device.executed_actions)}, screenshots={replay_device.screenshot_count}"
            )

            # Delete memory fact check
            store.delete_memory(fact.memory_id)
            print(f"[6] Remaining memory facts after delete: {len(store.list_memory())}")


def main() -> None:
    asyncio.run(_run_demo())


if __name__ == "__main__":
    main()
