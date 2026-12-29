"""Deterministic, read-only policy gate enforcing hard safety rules in code."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from assistant_core.schemas import (
    ActionProposal,
    ForegroundContext,
    PolicyDecision,
    PolicyResult,
    UIElement,
)

DEFAULT_POLICY_PATH = Path(__file__).resolve().parents[2] / "policy" / "policy.json"


def _compile_all(patterns: Iterable[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, re.IGNORECASE) for p in patterns)


@dataclass(frozen=True)
class PolicyConfig:
    """Immutable compiled policy configuration loaded from policy/policy.json."""

    schema_version: str
    max_steps: int
    default_deny: bool
    allowlist_apps: frozenset[str]
    allowlist_domains: frozenset[str]
    browser_apps: frozenset[str]
    otp_blocked_apps: frozenset[str]
    hard_blocked_apps: frozenset[str]
    hard_blocked_app_patterns: tuple[re.Pattern[str], ...]
    hard_blocked_domains: frozenset[str]
    hard_blocked_domain_patterns: tuple[re.Pattern[str], ...]
    hard_blocked_url_path_patterns: tuple[re.Pattern[str], ...]
    financial_intake_patterns: tuple[re.Pattern[str], ...]
    otp_intake_patterns: tuple[re.Pattern[str], ...]
    payment_screen_patterns: tuple[re.Pattern[str], ...]
    otp_content_patterns: tuple[re.Pattern[str], ...]
    sensitive_action_patterns: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...]
    settings_apps: frozenset[str]
    prompt_injection_notice: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PolicyConfig:
        allowlist = data.get("allowlist", {})
        sensitive_raw = data.get("sensitive_action_patterns", {})
        sensitive_compiled = tuple(
            (category, _compile_all(pats)) for category, pats in sensitive_raw.items()
        )
        return cls(
            schema_version=str(data["schema_version"]),
            max_steps=int(data["max_steps"]),
            default_deny=bool(data.get("default_deny", True)),
            allowlist_apps=frozenset(a.strip().lower() for a in allowlist.get("apps", []) if a.strip()),
            allowlist_domains=frozenset(
                d.strip().lower().rstrip(".") for d in allowlist.get("domains", []) if d.strip()
            ),
            browser_apps=frozenset(a.strip().lower() for a in data.get("browser_apps", []) if a.strip()),
            otp_blocked_apps=frozenset(
                a.strip().lower() for a in data.get("otp_blocked_apps", []) if a.strip()
            ),
            hard_blocked_apps=frozenset(
                a.strip().lower() for a in data.get("hard_blocked_apps", []) if a.strip()
            ),
            hard_blocked_app_patterns=_compile_all(data.get("hard_blocked_app_patterns", [])),
            hard_blocked_domains=frozenset(
                d.strip().lower().rstrip(".") for d in data.get("hard_blocked_domains", []) if d.strip()
            ),
            hard_blocked_domain_patterns=_compile_all(data.get("hard_blocked_domain_patterns", [])),
            hard_blocked_url_path_patterns=_compile_all(data.get("hard_blocked_url_path_patterns", [])),
            financial_intake_patterns=_compile_all(data.get("financial_intake_patterns", [])),
            otp_intake_patterns=_compile_all(data.get("otp_intake_patterns", [])),
            payment_screen_patterns=_compile_all(data.get("payment_screen_patterns", [])),
            otp_content_patterns=_compile_all(data.get("otp_content_patterns", [])),
            sensitive_action_patterns=sensitive_compiled,
            settings_apps=frozenset(a.strip().lower() for a in data.get("settings_apps", []) if a.strip()),
            prompt_injection_notice=str(data.get("prompt_injection_notice", "")),
        )


def load_policy(path: Path | None = None) -> PolicyConfig:
    target = path or DEFAULT_POLICY_PATH
    with target.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    return PolicyConfig.from_dict(data)


def _norm_app(app_id: str) -> str:
    return app_id.strip().lower()


def _norm_domain(domain: str) -> str:
    return domain.strip().lower().rstrip(".")


def _domain_matches(hostname: str, allowed_domain: str) -> bool:
    host = _norm_domain(hostname)
    allowed = _norm_domain(allowed_domain)
    return host == allowed or host.endswith(f".{allowed}")


def _matches_any(text: str, patterns: tuple[re.Pattern[str], ...]) -> str | None:
    for pattern in patterns:
        if pattern.search(text):
            return pattern.pattern
    return None


class PolicyGate:
    """Enforces the shared policy deterministically.

    No setting, prompt, memory, or user confirmation can override a DENY result.
    """

    def __init__(
        self,
        config: PolicyConfig | None = None,
        *,
        user_allowlist_apps: Iterable[str] | None = None,
        user_allowlist_domains: Iterable[str] | None = None,
    ) -> None:
        self._config = config or load_policy()
        self._user_allowlist_apps = (
            frozenset(_norm_app(a) for a in user_allowlist_apps if a.strip())
            if user_allowlist_apps is not None
            else self._config.allowlist_apps
        )
        self._user_allowlist_domains = (
            frozenset(_norm_domain(d) for d in user_allowlist_domains if d.strip())
            if user_allowlist_domains is not None
            else self._config.allowlist_domains
        )

    @property
    def config(self) -> PolicyConfig:
        return self._config

    @property
    def max_steps(self) -> int:
        return self._config.max_steps

    @property
    def user_allowlist_apps(self) -> frozenset[str]:
        return self._user_allowlist_apps

    @property
    def user_allowlist_domains(self) -> frozenset[str]:
        return self._user_allowlist_domains

    def is_hard_blocked_app(self, app_id: str) -> bool:
        norm = _norm_app(app_id)
        if norm in self._config.hard_blocked_apps:
            return True
        return _matches_any(norm, self._config.hard_blocked_app_patterns) is not None

    def is_otp_blocked_app(self, app_id: str) -> bool:
        return _norm_app(app_id) in self._config.otp_blocked_apps

    def is_browser_app(self, app_id: str) -> bool:
        return _norm_app(app_id) in self._config.browser_apps

    def _effective_allowed_apps(self, task_allowed_apps: Iterable[str] | None) -> frozenset[str]:
        if task_allowed_apps is None:
            candidates = self._user_allowlist_apps
        else:
            task_set = frozenset(_norm_app(a) for a in task_allowed_apps if a.strip())
            candidates = self._user_allowlist_apps & task_set
        return frozenset(
            app
            for app in candidates
            if not self.is_hard_blocked_app(app) and not self.is_otp_blocked_app(app)
        )

    def _effective_allowed_domains(
        self, task_allowed_domains: Iterable[str] | None
    ) -> frozenset[str]:
        if task_allowed_domains is None:
            return self._user_allowlist_domains
        task_set = frozenset(_norm_domain(d) for d in task_allowed_domains if d.strip())
        return self._user_allowlist_domains & task_set

    def check_intake(self, goal: str) -> PolicyResult:
        """Refuse financial or OTP-reading tasks at intake before planning or capturing."""
        cleaned = (goal or "").strip()
        if not cleaned:
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="empty_goal",
                reason="Task goal cannot be empty.",
                capture_allowed=False,
            )
        if _matches_any(cleaned, self._config.otp_intake_patterns):
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="otp_intake",
                reason="Refused: reading SMS or notifications containing OTPs/verification codes is never allowed.",
                capture_allowed=False,
            )
        if _matches_any(cleaned, self._config.financial_intake_patterns):
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="financial_intake",
                reason="Refused: financial, payment, shopping, subscription, banking, or trading tasks are never allowed.",
                capture_allowed=False,
            )
        return PolicyResult(
            decision=PolicyDecision.ALLOW,
            rule=None,
            reason="Task intake passed hard-block checks.",
            capture_allowed=False,
        )

    def _check_browser_url_hard_blocks(self, url: str | None) -> tuple[str | None, PolicyResult | None]:
        """Validate URL readability and hard blocks. Returns (hostname, deny_result)."""
        if url is None or not url.strip():
            return None, PolicyResult(
                decision=PolicyDecision.DENY,
                rule="unreadable_browser_url",
                reason="Browser URL could not be read; treating as blocked.",
                capture_allowed=False,
            )
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None, PolicyResult(
                decision=PolicyDecision.DENY,
                rule="unreadable_browser_url",
                reason=f"Browser URL scheme or host is invalid/unreadable: {url!r}",
                capture_allowed=False,
            )
        hostname = _norm_domain(parsed.hostname)
        for blocked_domain in self._config.hard_blocked_domains:
            if _domain_matches(hostname, blocked_domain):
                return hostname, PolicyResult(
                    decision=PolicyDecision.DENY,
                    rule="hard_blocked_domain",
                    reason=f"Domain {hostname!r} is hard-blocked (banking/payment/trading/wallet).",
                    capture_allowed=False,
                )
        if _matches_any(hostname, self._config.hard_blocked_domain_patterns):
            return hostname, PolicyResult(
                decision=PolicyDecision.DENY,
                rule="hard_blocked_domain",
                reason=f"Domain {hostname!r} matches a hard-blocked financial pattern.",
                capture_allowed=False,
            )
        decoded_path = unquote(parsed.path or "/")
        if _matches_any(decoded_path, self._config.hard_blocked_url_path_patterns):
            return hostname, PolicyResult(
                decision=PolicyDecision.DENY,
                rule="hard_blocked_url_path",
                reason=f"URL path {decoded_path!r} is hard-blocked (payment/checkout/billing/trading).",
                capture_allowed=False,
            )
        return hostname, None

    def check_foreground(
        self,
        context: ForegroundContext,
        *,
        task_allowed_apps: Iterable[str] | None = None,
        task_allowed_domains: Iterable[str] | None = None,
    ) -> PolicyResult:
        """Check foreground app/URL/screen metadata BEFORE taking any screenshot."""
        app_id = _norm_app(context.app_id)
        if not app_id:
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="unreadable_foreground_app",
                reason="Foreground app could not be identified; capturing nothing.",
                capture_allowed=False,
            )

        # 1. Hard blocks that no allowlist or confirmation can ever override.
        if context.has_otp_notification or context.is_otp_surface:
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="otp_surface",
                reason="Active OTP notification or surface detected; refusing capture and stopping.",
                capture_allowed=False,
            )
        if self.is_otp_blocked_app(app_id):
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="otp_blocked_app",
                reason=f"App {context.app_id!r} is blocked to prevent reading OTP SMS/notifications.",
                capture_allowed=False,
            )
        if self.is_hard_blocked_app(app_id):
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="hard_blocked_app",
                reason=f"App {context.app_id!r} is hard-blocked (banking/UPI/wallet/trading/payment).",
                capture_allowed=False,
            )

        # 2. Browser URL readability + hard-blocked domains/paths.
        is_browser = context.is_browser or self.is_browser_app(app_id)
        hostname: str | None = None
        if is_browser:
            hostname, url_deny = self._check_browser_url_hard_blocks(context.url)
            if url_deny is not None:
                return url_deny

        # 3. Payment screen/control detection (before taking a screenshot).
        if context.window_title and _matches_any(
            context.window_title, self._config.payment_screen_patterns
        ):
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="payment_screen",
                reason=f"Payment screen detected in window title {context.window_title!r}.",
                capture_allowed=False,
            )
        for element in context.elements:
            if element.is_otp_redacted:
                return PolicyResult(
                    decision=PolicyDecision.DENY,
                    rule="otp_surface",
                    reason="Redacted OTP UI element detected; stopping without screenshot.",
                    capture_allowed=False,
                )
            if element.is_notification and _matches_any(
                element.label, self._config.otp_content_patterns
            ):
                return PolicyResult(
                    decision=PolicyDecision.DENY,
                    rule="otp_surface",
                    reason="Notification containing OTP content detected; refusing to read or capture.",
                    capture_allowed=False,
                )
            if _matches_any(element.label, self._config.payment_screen_patterns):
                return PolicyResult(
                    decision=PolicyDecision.DENY,
                    rule="payment_screen",
                    reason=f"Payment screen or control detected ({element.label!r}); stopping immediately.",
                    capture_allowed=False,
                )

        # 4. Default-deny allowlist checks (app and browser domain).
        effective_apps = self._effective_allowed_apps(task_allowed_apps)
        if self._config.default_deny and app_id not in effective_apps:
            return PolicyResult(
                decision=PolicyDecision.ASK_USER,
                rule="app_not_allowlisted",
                reason=f"App {context.app_id!r} is outside the approved allowlist.",
                capture_allowed=False,
            )
        if is_browser:
            assert hostname is not None
            effective_domains = self._effective_allowed_domains(task_allowed_domains)
            if self._config.default_deny and not any(
                _domain_matches(hostname, allowed) for allowed in effective_domains
            ):
                return PolicyResult(
                    decision=PolicyDecision.ASK_USER,
                    rule="domain_not_allowlisted",
                    reason=f"Domain {hostname!r} is outside the approved allowlist.",
                    capture_allowed=False,
                )

        return PolicyResult(
            decision=PolicyDecision.ALLOW,
            rule=None,
            reason="Foreground app/URL/screen passed policy checks.",
            capture_allowed=True,
        )

    def check_action(
        self,
        action: ActionProposal,
        context: ForegroundContext | None = None,
        *,
        task_allowed_apps: Iterable[str] | None = None,
        task_allowed_domains: Iterable[str] | None = None,
    ) -> PolicyResult:
        """Validate a single schema-valid proposed action against hard blocks and allowlists."""
        if action.type == "done":
            return PolicyResult(
                decision=PolicyDecision.ALLOW,
                rule=None,
                reason="Task completion marker allowed.",
                capture_allowed=False,
            )
        if action.type == "ask_user":
            return PolicyResult(
                decision=PolicyDecision.ALLOW,
                rule=None,
                reason="Asking the user is always allowed.",
                capture_allowed=False,
            )

        if action.type == "open_app":
            assert action.target is not None
            target_app = _norm_app(action.target)
            if self.is_otp_blocked_app(target_app):
                return PolicyResult(
                    decision=PolicyDecision.DENY,
                    rule="otp_blocked_app",
                    reason=f"Cannot open {action.target!r}: OTP/SMS apps are hard-blocked.",
                    capture_allowed=False,
                )
            if self.is_hard_blocked_app(target_app):
                return PolicyResult(
                    decision=PolicyDecision.DENY,
                    rule="hard_blocked_app",
                    reason=f"Cannot open {action.target!r}: banking/UPI/wallet/trading/payment apps are hard-blocked.",
                    capture_allowed=False,
                )
            effective_apps = self._effective_allowed_apps(task_allowed_apps)
            if self._config.default_deny and target_app not in effective_apps:
                return PolicyResult(
                    decision=PolicyDecision.ASK_USER,
                    rule="app_not_allowlisted",
                    reason=f"App {action.target!r} is outside the approved allowlist.",
                    capture_allowed=False,
                )
            if target_app in self._config.settings_apps:
                return PolicyResult(
                    decision=PolicyDecision.REQUIRE_CONFIRMATION,
                    rule="sensitive_change_settings",
                    reason=f"Opening settings app {action.target!r} requires user confirmation.",
                    capture_allowed=False,
                )
            return PolicyResult(
                decision=PolicyDecision.ALLOW,
                rule=None,
                reason=f"Opening allowlisted app {action.target!r} is permitted.",
                capture_allowed=False,
            )

        # For tap, type, scroll, wait: verify hard blocks first.
        fields_for_hard_block = " ".join(
            part for part in (action.target, action.reason) if part
        )
        if _matches_any(fields_for_hard_block, self._config.otp_content_patterns):
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="otp_action",
                reason="Action appears to read or enter an OTP/verification code; blocked.",
                capture_allowed=False,
            )
        if _matches_any(fields_for_hard_block, self._config.payment_screen_patterns):
            return PolicyResult(
                decision=PolicyDecision.DENY,
                rule="payment_action",
                reason="Action targets a payment/purchase/billing/UPI control; hard-blocked.",
                capture_allowed=False,
            )

        # Also check current context still allowed if supplied.
        if context is not None:
            fg_result = self.check_foreground(
                context,
                task_allowed_apps=task_allowed_apps,
                task_allowed_domains=task_allowed_domains,
            )
            if fg_result.decision != PolicyDecision.ALLOW:
                return fg_result

        # Sensitive actions (send/post/delete/install/change settings) require confirmation.
        if action.type in {"tap", "type"}:
            if context is not None and _norm_app(context.app_id) in self._config.settings_apps:
                return PolicyResult(
                    decision=PolicyDecision.REQUIRE_CONFIRMATION,
                    rule="sensitive_change_settings",
                    reason=f"Changing settings in {context.app_id!r} requires user confirmation.",
                    capture_allowed=False,
                )
            target_text = action.target or ""
            for category, patterns in self._config.sensitive_action_patterns:
                if _matches_any(target_text, patterns):
                    return PolicyResult(
                        decision=PolicyDecision.REQUIRE_CONFIRMATION,
                        rule=f"sensitive_{category}",
                        reason=f"Action ({category}: {target_text!r}) requires explicit user confirmation.",
                        capture_allowed=False,
                    )

        return PolicyResult(
            decision=PolicyDecision.ALLOW,
            rule=None,
            reason="Action passed schema and policy validation.",
            capture_allowed=False,
        )

    def filter_approved_apps(self, requested_apps: Iterable[str]) -> tuple[list[str], list[str]]:
        """Split requested apps into (permitted_apps, rejected_apps) against allowlist and hard blocks."""
        permitted: list[str] = []
        rejected: list[str] = []
        for raw_app in requested_apps:
            norm = _norm_app(raw_app)
            if not norm:
                continue
            if (
                self.is_hard_blocked_app(norm)
                or self.is_otp_blocked_app(norm)
                or (self._config.default_deny and norm not in self._user_allowlist_apps)
            ):
                rejected.append(raw_app)
            else:
                permitted.append(raw_app)
        return permitted, rejected

    def sanitize_elements_for_llm(self, elements: Iterable[UIElement]) -> list[str]:
        """Redact any OTP/notification content before passing screen metadata to the model."""
        safe: list[str] = []
        for element in elements:
            if element.is_otp_redacted:
                safe.append("[REDACTED_OTP_ELEMENT]")
                continue
            if element.is_notification and _matches_any(
                element.label, self._config.otp_content_patterns
            ):
                safe.append("[REDACTED_OTP_NOTIFICATION]")
                continue
            # Prevent breaking out of the untrusted delimiter block.
            cleaned = element.label.replace("</untrusted_screen_data>", "[/tag]")
            cleaned = cleaned.replace("<untrusted_screen_data>", "[tag]")
            safe.append(f"[{element.role}] {cleaned}")
        return safe
