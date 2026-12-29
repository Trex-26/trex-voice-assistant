"""Deterministic secret blocker and relevance selector for user memory facts."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from assistant_core.schemas import MemoryFact

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "app",
        "are",
        "as",
        "at",
        "be",
        "by",
        "do",
        "for",
        "from",
        "get",
        "i",
        "in",
        "into",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "open",
        "or",
        "please",
        "put",
        "run",
        "save",
        "set",
        "show",
        "some",
        "that",
        "the",
        "this",
        "to",
        "up",
        "use",
        "want",
        "with",
        "write",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Secret detection patterns — any match blocks storing the fact in memory.
_PASSWORD_PATTERNS = (
    re.compile(r"\b(password|passphrase|passwd|pwd)\b\s*[:=]\s*\S+", re.IGNORECASE),
    re.compile(r"\b(password|passphrase|passwd|pwd)\s+(is|was|are)\s+\S+", re.IGNORECASE),
    re.compile(
        r"\bmy\s+(?:[a-z0-9]+\s+){0,2}(password|passphrase|passwd|pwd)\b(?!\s+manager\b)",
        re.IGNORECASE,
    ),
)

_OTP_PATTERNS = (
    re.compile(r"\botp\b", re.IGNORECASE),
    re.compile(r"\bone[-\s]?time\s+(password|pin|code)\b", re.IGNORECASE),
    re.compile(r"\bverification\s+code\b", re.IGNORECASE),
    re.compile(r"\bsecurity\s+code\b", re.IGNORECASE),
    re.compile(r"\b(2fa|mfa)\s+(code|pin|secret|backup)\b", re.IGNORECASE),
)

_PIN_PATTERNS = (
    re.compile(r"\b(upi|atm|debit|credit|card|bank|login|app)\s*pin\b", re.IGNORECASE),
    re.compile(r"\bmpin\b", re.IGNORECASE),
    re.compile(r"\b(cvv|cvc|cid)\b(\s*[:=]?\s*\d{3,4})?", re.IGNORECASE),
    re.compile(r"\b\d{1,2}[-\s]?digit\s+pin\b", re.IGNORECASE),
    re.compile(r"\bpin\s*[:=]\s*\d{4,8}\b", re.IGNORECASE),
    re.compile(r"\bpin\s+(is|was)\s+\d{4,8}\b", re.IGNORECASE),
)

_API_KEY_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{20,}\b", re.IGNORECASE),
    re.compile(r"\bapi[_\s-]?key\s*[:=]\s*\S+", re.IGNORECASE),
)

_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[\s-]?){13,19}(?!\d)")
_CARD_GROUPED_RE = re.compile(r"(?<!\d)\d{4}[\s-]\d{4}[\s-]\d{4}[\s-]\d{1,7}(?!\d)")
_CARD_LABEL_RE = re.compile(r"\b(card\s*number|credit\s*card|debit\s*card|cc\s*#)\b", re.IGNORECASE)


def _passes_luhn(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        num = int(ch)
        if idx % 2 == 1:
            num *= 2
            if num > 9:
                num -= 9
        total += num
    return total % 10 == 0


def detect_secret(text: str) -> str | None:
    """Return a secret category name if text looks like a password, OTP, PIN, card, or API key."""
    if not text:
        return None
    for pat in _OTP_PATTERNS:
        if pat.search(text):
            return "otp"
    for pat in _PASSWORD_PATTERNS:
        if pat.search(text):
            return "password"
    for pat in _PIN_PATTERNS:
        if pat.search(text):
            return "pin"
    for pat in _API_KEY_PATTERNS:
        if pat.search(text):
            return "api_key"
    if _CARD_GROUPED_RE.search(text):
        return "card_number"
    for match in _CARD_CANDIDATE_RE.finditer(text):
        digits = re.sub(r"[\s-]", "", match.group(0))
        if _passes_luhn(digits):
            return "card_number"
        if _CARD_LABEL_RE.search(text):
            return "card_number"
    return None


def _tokenize(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(text.lower())
        if len(tok) >= 2 and tok not in _STOPWORDS
    }


def _app_stems(apps: Iterable[str]) -> set[str]:
    stems: set[str] = set()
    for app in apps:
        cleaned = app.strip().lower()
        if cleaned.endswith(".exe"):
            cleaned = cleaned[:-4]
        for tok in _tokenize(cleaned):
            if tok not in {"com", "org", "net", "app", "android"}:
                stems.add(tok)
    return stems


def rank_relevant_memory(
    goal: str,
    facts: Sequence[MemoryFact],
    *,
    apps: Iterable[str] = (),
    limit: int = 5,
) -> list[MemoryFact]:
    """Return up to `limit` memory facts relevant to the task goal/apps (zero extra LLM calls)."""
    if limit <= 0 or not facts:
        return []
    goal_tokens = _tokenize(goal)
    app_tokens = _app_stems(apps)
    if not goal_tokens and not app_tokens:
        return []

    scored: list[tuple[float, float, MemoryFact]] = []
    for fact in facts:
        content_tokens = _tokenize(fact.content)
        tag_tokens: set[str] = set()
        for tag in fact.tags:
            tag_tokens |= _tokenize(tag)

        score = 0.0
        score += 1.0 * len(goal_tokens & content_tokens)
        score += 2.0 * len(goal_tokens & tag_tokens)
        score += 1.5 * len(app_tokens & content_tokens)
        score += 2.0 * len(app_tokens & tag_tokens)

        if score > 0.0:
            scored.append((score, fact.updated_at.timestamp(), fact))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:limit]]
