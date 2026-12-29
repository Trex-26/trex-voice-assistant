"""Execute the shared cross-platform policy/policy_test_cases.json suite."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from assistant_core.policy import PolicyGate, load_policy
from assistant_core.schemas import ActionProposal, ForegroundContext, UIElement

VECTORS_PATH = Path(__file__).resolve().parents[1] / "policy" / "policy_test_cases.json"
VECTORS: dict[str, Any] = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
POLICY_CONFIG = load_policy()


@pytest.mark.parametrize("case", VECTORS["intake_cases"], ids=lambda c: c["id"])
def test_shared_intake_case(case: dict[str, Any]) -> None:
    gate = PolicyGate(POLICY_CONFIG)
    result = gate.check_intake(case["goal"])
    assert result.decision.value == case["expected_decision"]
    assert result.rule == case["expected_rule"]


@pytest.mark.parametrize("case", VECTORS["foreground_cases"], ids=lambda c: c["id"])
def test_shared_foreground_case(case: dict[str, Any]) -> None:
    gate = PolicyGate(
        POLICY_CONFIG,
        user_allowlist_apps=case["user_allowlist_apps"],
        user_allowlist_domains=case["user_allowlist_domains"],
    )
    context = ForegroundContext(
        app_id=case["app_id"],
        window_title=case["window_title"],
        url=case["url"],
        is_browser=case["is_browser"],
        elements=[UIElement(label=lbl) for lbl in case["elements"]],
        has_otp_notification=case["has_otp_notification"],
    )
    result = gate.check_foreground(
        context,
        task_allowed_apps=case["task_allowed_apps"],
    )
    assert result.decision.value == case["expected_decision"]
    assert result.capture_allowed is case["expected_capture_allowed"]
    assert result.rule == case["expected_rule"]


@pytest.mark.parametrize("case", VECTORS["action_cases"], ids=lambda c: c["id"])
def test_shared_action_case(case: dict[str, Any]) -> None:
    gate = PolicyGate(
        POLICY_CONFIG,
        user_allowlist_apps=case["user_allowlist_apps"],
    )
    action = ActionProposal.model_validate(case["action"])
    result = gate.check_action(
        action,
        task_allowed_apps=case["task_allowed_apps"],
    )
    assert result.decision.value == case["expected_decision"]
    assert result.rule == case["expected_rule"]


def test_default_policy_json_is_default_deny() -> None:
    assert POLICY_CONFIG.default_deny is True
    assert POLICY_CONFIG.max_steps == 30
    assert len(POLICY_CONFIG.allowlist_apps) == 0
    assert len(POLICY_CONFIG.allowlist_domains) == 0


def test_url_spoofing_and_encoded_checkout_blocked() -> None:
    gate = PolicyGate(
        POLICY_CONFIG,
        user_allowlist_apps=["chrome.exe"],
        user_allowlist_domains=["example.com"],
    )
    # Userinfo spoofing
    ctx1 = ForegroundContext(
        app_id="chrome.exe",
        url="https://example.com@paypal.com/home",
        is_browser=True,
    )
    r1 = gate.check_foreground(ctx1)
    assert r1.decision.value == "deny"
    assert r1.rule == "hard_blocked_domain"
    assert r1.capture_allowed is False

    # Encoded checkout path
    ctx2 = ForegroundContext(
        app_id="chrome.exe",
        url="https://example.com/%63heckout",
        is_browser=True,
    )
    r2 = gate.check_foreground(ctx2)
    assert r2.decision.value == "deny"
    assert r2.rule == "hard_blocked_url_path"
    assert r2.capture_allowed is False

    # Non-http scheme
    for bad_url in ("about:blank", "chrome://settings", "javascript:alert(1)", "   "):
        ctx3 = ForegroundContext(app_id="chrome.exe", url=bad_url, is_browser=True)
        r3 = gate.check_foreground(ctx3)
        assert r3.decision.value == "deny"
        assert r3.rule == "unreadable_browser_url"
        assert r3.capture_allowed is False
