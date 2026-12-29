"""Tests for memory injection into controller + saving & verified routine replay."""

from __future__ import annotations

from pathlib import Path

import pytest

from assistant_core.controller import TaskController
from assistant_core.fake_device import FakeDevice
from assistant_core.keystore import InMemorySecretStore
from assistant_core.llm import MockLLMAdapter
from assistant_core.policy import PolicyGate
from assistant_core.schemas import (
    ActionProposal,
    ForegroundContext,
    PolicyResult,
    RoutineRecord,
    RoutineStep,
    TaskState,
    UIElement,
)
from assistant_core.sqlite_store import EncryptedSQLiteStore


def _notepad_ctx(elements: list[UIElement] | None = None) -> ForegroundContext:
    return ForegroundContext(
        app_id="notepad.exe",
        window_title="notes.txt - Notepad",
        elements=elements if elements is not None else [UIElement(label="Document editor", role="textbox")],
    )


async def test_controller_sends_only_relevant_memory_facts(tmp_path: Path) -> None:
    ks = InMemorySecretStore()
    with EncryptedSQLiteStore(tmp_path / "mem.db", secret_store=ks) as store:
        store.add_memory_fact(
            "Save meeting notes using bullet points.",
            tags=["notepad", "meeting"],
            approved=True,
        )
        store.add_memory_fact(
            "My favorite movie is Interstellar.",
            tags=["movies"],
            approved=True,
        )
        policy = PolicyGate(user_allowlist_apps=["notepad.exe"])
        device = FakeDevice(_notepad_ctx())
        llm = MockLLMAdapter(
            responses=[ActionProposal(type="done", target=None, value=None, reason="Done")]
        )
        controller = TaskController(policy=policy, llm=llm, device=device, store=store)

        await controller.submit_task("Write meeting notes in Notepad")
        controller.approve()
        final = await controller.wait()

        assert final is not None and final.state == TaskState.DONE
        sent_text = llm.received_messages[0][1]["content"][0]["text"]
        assert "bullet points" in sent_text
        assert "Interstellar" not in sent_text


async def test_save_successful_task_as_routine_and_replay_verifies_screen_and_policy(
    tmp_path: Path,
) -> None:
    ks = InMemorySecretStore()
    with EncryptedSQLiteStore(tmp_path / "routines.db", secret_store=ks) as store:
        policy = PolicyGate(user_allowlist_apps=["notepad.exe"])
        device = FakeDevice(_notepad_ctx())
        llm = MockLLMAdapter(
            responses=[
                ActionProposal(
                    type="type",
                    target="Document editor",
                    value="Daily standup template",
                    reason="Insert template",
                ),
                ActionProposal(type="done", target=None, value=None, reason="Template ready"),
            ]
        )
        controller = TaskController(policy=policy, llm=llm, device=device, store=store)

        rec = await controller.submit_task("Insert standup template in Notepad")
        controller.approve()
        done_rec = await controller.wait()
        assert done_rec is not None and done_rec.state == TaskState.DONE

        routine = store.save_task_as_routine(rec.task_id, name="Standup template")
        assert routine.steps[0].expected_app_id == "notepad.exe"
        assert routine.steps[0].expected_target == "Document editor"

        # Replay on matching screen: requires approval, takes fresh screenshot, executes step, zero LLM calls!
        replay_device = FakeDevice(_notepad_ctx())
        replay_llm = MockLLMAdapter()
        replay_ctrl = TaskController(
            policy=policy, llm=replay_llm, device=replay_device, store=store
        )
        r_rec = await replay_ctrl.submit_routine(routine)
        assert r_rec.state == TaskState.AWAITING_APPROVAL
        replay_ctrl.approve()
        r_final = await replay_ctrl.wait()
        assert r_final is not None and r_final.state == TaskState.DONE
        assert replay_llm.action_calls == 0
        assert replay_device.screenshot_count >= 1
        assert len(replay_device.executed_actions) == 1

        # Replay when target element is MISSING on screen: stops and asks user without executing!
        mismatch_device = FakeDevice(_notepad_ctx([UIElement(label="Different dialog")]))
        mismatch_ctrl = TaskController(
            policy=policy, llm=MockLLMAdapter(), device=mismatch_device, store=store
        )
        await mismatch_ctrl.submit_routine(routine)
        mismatch_ctrl.approve()
        m_final = await mismatch_ctrl.wait()
        assert m_final is not None and m_final.state == TaskState.AWAITING_USER_INPUT
        assert mismatch_device.executed_actions == []

        # Replay when foreground switched to blocked banking app: 0 screenshots, stopped!
        blocked_policy = PolicyGate(user_allowlist_apps=["notepad.exe", "com.snapwork.hdfc"])
        blocked_device = FakeDevice(
            ForegroundContext(app_id="com.snapwork.hdfc", window_title="HDFC Bank")
        )
        blocked_ctrl = TaskController(
            policy=blocked_policy, llm=MockLLMAdapter(), device=blocked_device, store=store
        )
        await blocked_ctrl.submit_routine(routine)
        blocked_ctrl.approve()
        b_final = await blocked_ctrl.wait()
        assert b_final is not None and b_final.state == TaskState.STOPPED
        assert blocked_device.screenshot_count == 0
        assert blocked_device.executed_actions == []


async def test_routine_still_refuses_financial_or_sensitive_without_confirmation(
    tmp_path: Path,
) -> None:
    ks = InMemorySecretStore()
    with EncryptedSQLiteStore(tmp_path / "r2.db", secret_store=ks) as store:
        # Tampered financial routine refused at intake
        bad_routine = RoutineRecord(
            routine_id="bad1",
            name="Pay Ravi",
            goal="Send ₹500 to Ravi",
            allowed_apps=["com.phonepe.app"],
            steps=[
                RoutineStep(
                    step_number=1,
                    action=ActionProposal(type="tap", target="Pay Now", value=None, reason="pay"),
                )
            ],
        )
        policy = PolicyGate(user_allowlist_apps=["notepad.exe", "com.phonepe.app"])
        ctrl = TaskController(policy=policy, llm=MockLLMAdapter(), device=FakeDevice(), store=store)
        rec = await ctrl.submit_routine(bad_routine)
        assert rec.state == TaskState.REFUSED

        # Routine containing a sensitive Send step still asks for confirmation!
        send_routine = RoutineRecord(
            routine_id="send1",
            name="Send greeting",
            goal="Send a greeting message",
            allowed_apps=["notepad.exe"],
            steps=[
                RoutineStep(
                    step_number=1,
                    action=ActionProposal(type="tap", target="Send", value=None, reason="send"),
                    expected_app_id="notepad.exe",
                    expected_target="Send",
                )
            ],
        )
        confirm_hits: list[str | None] = []

        async def decline(_action: ActionProposal, result: PolicyResult) -> bool:
            confirm_hits.append(result.rule)
            return False

        dev2 = FakeDevice(_notepad_ctx([UIElement(label="Send", role="button")]))
        ctrl2 = TaskController(
            policy=policy,
            llm=MockLLMAdapter(),
            device=dev2,
            store=store,
            confirm_callback=decline,
        )
        await ctrl2.submit_routine(send_routine)
        ctrl2.approve()
        final2 = await ctrl2.wait()
        assert confirm_hits == ["sensitive_send"]
        assert final2 is not None and final2.state == TaskState.STOPPED
        assert dev2.executed_actions == []


def test_only_done_tasks_can_be_saved_as_routine(tmp_path: Path) -> None:
    ks = InMemorySecretStore()
    with EncryptedSQLiteStore(tmp_path / "r3.db", secret_store=ks) as store:
        from assistant_core.schemas import TaskRecord

        store.create_task(TaskRecord(task_id="stopped1", goal="Stopped task", state=TaskState.STOPPED))
        with pytest.raises(ValueError, match="Only completed"):
            store.save_task_as_routine("stopped1", name="Should fail")
