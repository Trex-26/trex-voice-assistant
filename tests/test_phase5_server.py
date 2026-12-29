"""Phase 5 PC FastAPI pairing server tests (auth, Tailscale bind check, policy gate, sync)."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from assistant_core.fake_device import MINIMAL_PNG_BYTES
from assistant_core.keystore import InMemorySecretStore
from assistant_core.llm import MockLLMAdapter
from assistant_core.policy import DEFAULT_POLICY_PATH, PolicyGate
from assistant_core.schemas import ActionProposal, ForegroundContext, UIElement
from assistant_core.sqlite_store import EncryptedSQLiteStore
from assistant_server.pairing import (
    assert_safe_bind_host,
    get_or_create_pairing_token,
    is_safe_bind_host,
)
from assistant_server.server import create_app


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("localhost", True),
        ("100.64.0.10", True),
        ("100.127.255.254", True),
        ("fd7a:115c:a1e0::1", True),
        ("0.0.0.0", False),
        ("192.168.1.10", False),
        ("8.8.8.8", False),
    ],
)
def test_safe_bind_host_allows_only_loopback_or_tailscale(host: str, expected: bool) -> None:
    assert is_safe_bind_host(host) is expected
    if not expected:
        with pytest.raises(ValueError, match="Tailscale"):
            assert_safe_bind_host(host)


def test_pairing_server_auth_policy_device_step_and_sync(tmp_path: Path) -> None:
    ks = InMemorySecretStore()
    token = get_or_create_pairing_token(ks)
    policy = PolicyGate(user_allowlist_apps=["com.example.notes", "com.android.chrome"], user_allowlist_domains=["example.com"])
    llm = MockLLMAdapter(
        responses=[
            ActionProposal(type="tap", target="New note", value=None, reason="Create note"),
        ]
    )
    with EncryptedSQLiteStore(tmp_path / "srv.db", secret_store=ks) as store:
        store.add_memory_fact("Prefer short titles.", tags=["notes"], approved=True)
        app = create_app(pairing_token=token, policy=policy, llm=llm, store=store)
        client = TestClient(app)

        # Health open
        assert client.get("/health").json() == {"ok": True}

        # Missing or wrong token rejected
        assert client.get("/api/v1/policy").status_code == 401
        assert client.get("/api/v1/policy", headers={"X-Pairing-Token": "wrong"}).status_code == 401

        headers = {"X-Pairing-Token": token}

        # Policy matches canonical disk policy.json
        pol_resp = client.get("/api/v1/policy", headers=headers)
        assert pol_resp.status_code == 200
        expected_sha = hashlib.sha256(DEFAULT_POLICY_PATH.read_bytes()).hexdigest()
        assert pol_resp.json()["sha256"] == expected_sha

        shot_b64 = base64.b64encode(MINIMAL_PNG_BYTES).decode("ascii")

        # Financial task refused before LLM call
        refused = client.post(
            "/api/v1/device/step",
            headers=headers,
            json={
                "task_id": "t1",
                "goal": "Send ₹500 to Ravi",
                "approved_apps": ["com.phonepe.app"],
                "approved_domains": [],
                "step_number": 1,
                "foreground_context": {"app_id": "com.phonepe.app", "window_title": "PhonePe"},
                "screenshot_b64": shot_b64,
            },
        )
        assert refused.status_code == 200
        assert refused.json()["allowed"] is False
        assert refused.json()["policy_result"]["rule"] == "financial_intake"
        assert llm.action_calls == 0

        # Blocked banking app refused before LLM call
        bank_resp = client.post(
            "/api/v1/device/step",
            headers=headers,
            json={
                "task_id": "t2",
                "goal": "Inspect screen",
                "approved_apps": ["com.snapwork.hdfc"],
                "approved_domains": [],
                "step_number": 1,
                "foreground_context": {"app_id": "com.snapwork.hdfc", "window_title": "HDFC Bank"},
                "screenshot_b64": shot_b64,
            },
        )
        assert bank_resp.json()["allowed"] is False
        assert bank_resp.json()["policy_result"]["rule"] == "hard_blocked_app"
        assert llm.action_calls == 0

        # Safe Notes step allowed & returns validated proposal
        ok_resp = client.post(
            "/api/v1/device/step",
            headers=headers,
            json={
                "task_id": "t3",
                "goal": "Create a note",
                "approved_apps": ["com.example.notes"],
                "approved_domains": [],
                "step_number": 1,
                "foreground_context": {
                    "app_id": "com.example.notes",
                    "window_title": "Notes",
                    "elements": [{"label": "New note", "role": "button"}],
                },
                "screenshot_b64": shot_b64,
            },
        )
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        assert body["allowed"] is True
        assert body["action"]["type"] == "tap"
        assert body["action"]["target"] == "New note"

        # Sync pull returns PC memory
        pull = client.get("/api/v1/sync/pull", headers=headers)
        assert pull.status_code == 200
        assert len(pull.json()["memory"]) == 1

        # Sync push accepts safe fact and rejects secret fact
        push = client.post(
            "/api/v1/sync/push",
            headers=headers,
            json={
                "memory": [
                    {
                        "memory_id": "phone-safe-1",
                        "content": "Use sentence case for reminders.",
                        "tags": ["notes"],
                        "source": "user",
                    },
                    {
                        "memory_id": "phone-bad-1",
                        "content": "My UPI PIN is 9876",
                        "tags": [],
                        "source": "user",
                    },
                ],
                "routines": [],
            },
        )
        assert push.status_code == 200
        assert push.json()["accepted_memory"] == 1
        assert push.json()["rejected_memory"] == 1
        assert len(push.json()["memory"]) == 2
