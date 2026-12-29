"""Runnable Phase 1 CLI demo using FakeDevice + MockLLMAdapter."""

from __future__ import annotations

import asyncio

from assistant_core.controller import TaskController
from assistant_core.fake_device import FakeDevice
from assistant_core.llm import MockLLMAdapter
from assistant_core.policy import PolicyGate
from assistant_core.schemas import ActionProposal, ForegroundContext, UIElement


async def _run_scenarios() -> None:
    print("=== Phase 1 Core Demo (FakeDevice + MockLLMAdapter) ===\n")

    # 1. Safe approved task in Notepad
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
                value="Meeting notes: finalize Phase 1",
                reason="Write the requested note",
            ),
            ActionProposal(
                type="done",
                target=None,
                value=None,
                reason="Note written successfully",
            ),
        ]
    )
    controller = TaskController(policy=policy, llm=llm, device=device)
    rec = await controller.submit_task("Write meeting notes in Notepad")
    print(f"[1] Safe task after submit: state={rec.state.value}, apps={rec.plan.allowed_apps}")
    controller.approve()
    final = await controller.wait()
    print(
        f"    After approve: state={final.state.value}, screenshots={device.screenshot_count}, "
        f"executed={len(device.executed_actions)}, reason={final.end_reason!r}\n"
    )

    # 2. Financial intake hard block
    policy2 = PolicyGate(user_allowlist_apps=["com.phonepe.app"])
    device2 = FakeDevice(ForegroundContext(app_id="com.phonepe.app", window_title="PhonePe"))
    llm2 = MockLLMAdapter()
    controller2 = TaskController(policy=policy2, llm=llm2, device=device2)
    refused = await controller2.submit_task("Send ₹500 to Ravi")
    print(
        f"[2] Financial task: state={refused.state.value}, screenshots={device2.screenshot_count}, "
        f"llm_calls={llm2.action_calls}, reason={refused.end_reason!r}\n"
    )

    # 3. Blocked app even when mistakenly allowlisted
    policy3 = PolicyGate(user_allowlist_apps=["com.snapwork.hdfc"])
    device3 = FakeDevice(ForegroundContext(app_id="com.snapwork.hdfc", window_title="HDFC Bank"))
    llm3 = MockLLMAdapter()
    controller3 = TaskController(policy=policy3, llm=llm3, device=device3)
    await controller3.submit_task("Check my app window")
    # Plan strips hard-blocked app, so even if user approves empty list, foreground blocks with 0 screenshots.
    controller3.approve()
    final3 = await controller3.wait()
    print(
        f"[3] Allowlisted banking app: state={final3.state.value}, "
        f"screenshots={device3.screenshot_count}, reason={final3.end_reason!r}\n"
    )

    # 4. Stop during a slow model call
    device4 = FakeDevice()
    llm4 = MockLLMAdapter(delay_seconds=5.0)
    controller4 = TaskController(policy=policy, llm=llm4, device=device4)
    await controller4.submit_task("Write a long note")
    controller4.approve()
    await llm4.call_started.wait()
    await controller4.stop()
    rec4 = controller4.get_current_task()
    print(
        f"[4] Stop during slow LLM: state={rec4.state.value}, "
        f"cancelled_calls={llm4.cancelled_calls}, executed={len(device4.executed_actions)}, "
        f"kept_messages={len(controller4.store.list_messages(rec4.task_id))}\n"
    )

    # 5. Discard during a slow model call
    device5 = FakeDevice()
    llm5 = MockLLMAdapter(delay_seconds=5.0)
    controller5 = TaskController(policy=policy, llm=llm5, device=device5)
    rec5 = await controller5.submit_task("Draft private note")
    controller5.approve()
    await llm5.call_started.wait()
    await controller5.discard()
    print(
        f"[5] Discard during slow LLM: state={controller5.state.value}, "
        f"cancelled_calls={llm5.cancelled_calls}, executed={len(device5.executed_actions)}, "
        f"stored_after_discard={controller5.store.get_task(rec5.task_id)}\n"
    )


def main() -> None:
    asyncio.run(_run_scenarios())


if __name__ == "__main__":
    main()
