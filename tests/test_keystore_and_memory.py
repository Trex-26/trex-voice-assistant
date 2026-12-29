"""Keystore abstraction, secret blocking, and memory relevance tests."""

from __future__ import annotations

import pytest

from assistant_core.keystore import (
    InMemorySecretStore,
    delete_api_key,
    get_api_key,
    get_or_create_db_key,
    set_api_key,
)
from assistant_core.memory_guard import detect_secret, rank_relevant_memory
from assistant_core.schemas import MemoryFact


def test_keystore_creates_persists_and_reuses_256bit_db_key() -> None:
    ks = InMemorySecretStore()
    key1 = get_or_create_db_key(ks)
    key2 = get_or_create_db_key(ks)
    assert len(key1) == 64
    int(key1, 16)  # valid hex
    assert key1 == key2


def test_keystore_rejects_corrupt_existing_db_key() -> None:
    ks = InMemorySecretStore()
    ks.set_secret("personal-computer-assistant", "sqlite-db-key", "not-hex")
    with pytest.raises(ValueError, match="64-character hex"):
        get_or_create_db_key(ks)


def test_keystore_api_key_crud() -> None:
    ks = InMemorySecretStore()
    assert get_api_key("openai", ks) is None
    set_api_key("OpenAI", "  sk-test-placeholder-value  ", ks)
    assert get_api_key("openai", ks) == "sk-test-placeholder-value"
    delete_api_key("openai", ks)
    assert get_api_key("openai", ks) is None


@pytest.mark.parametrize(
    ("text", "expected_kind"),
    [
        ("My Gmail password is hunter2", "password"),
        ("password: supersecretvalue", "password"),
        ("My WiFi pwd is abc12345", "password"),
        ("Your OTP is 482913", "otp"),
        ("Verification code 123456", "otp"),
        ("2FA code: 991122", "otp"),
        ("My UPI PIN is 4321", "pin"),
        ("ATM pin 1234", "pin"),
        ("CVV 912", "pin"),
        ("PIN is 5678", "pin"),
        ("Card number 4111 1111 1111 1111", "card_number"),
        ("4111-1111-1111-1111", "card_number"),
        ("4111111111111111", "card_number"),  # valid Luhn Visa test number
        ("api_key=abcdef1234567890", "api_key"),
        ("sk-abcdefghijklmnopqrstuvwxyz123456", "api_key"),
        ("AIzaSyD-1234567890abcdefghijklmno", "api_key"),
    ],
)
def test_detect_secret_blocks_sensitive_values(text: str, expected_kind: str) -> None:
    assert detect_secret(text) == expected_kind


@pytest.mark.parametrize(
    "safe_text",
    [
        "I prefer dark mode in Notepad.",
        "My favorite editor is VS Code.",
        "PIN code for my delivery address is 560001.",  # postal code, not a bank/UPI PIN
        "My password manager is Bitwarden.",
        "Meeting notes go in the Archive folder.",
        "I speak English and Hindi.",
    ],
)
def test_detect_secret_allows_safe_facts(safe_text: str) -> None:
    assert detect_secret(safe_text) is None


def test_rank_relevant_memory_returns_only_matching_facts() -> None:
    facts = [
        MemoryFact(
            memory_id="1",
            content="I prefer saving meeting notes in Markdown format.",
            tags=["notepad", "notes"],
        ),
        MemoryFact(
            memory_id="2",
            content="My favorite restaurant serves South Indian food.",
            tags=["food", "dining"],
        ),
        MemoryFact(
            memory_id="3",
            content="Always use bullet points for project summaries.",
            tags=["notes", "summaries"],
        ),
    ]
    selected = rank_relevant_memory(
        "Write meeting notes in Notepad", facts, apps=["notepad.exe"], limit=5
    )
    ids = [f.memory_id for f in selected]
    assert "1" in ids
    assert "3" in ids
    assert "2" not in ids  # irrelevant fact excluded
    assert ids[0] == "1"  # highest overlap (notepad + meeting + notes)
