package com.assistant.personal.offline

import com.assistant.personal.policy.PolicyDecision
import com.assistant.personal.policy.PolicyGate
import com.assistant.personal.policy.PolicyResult

/**
 * Guardrails for Android Offline mode (Gemma 4 E2B on-device): simple single-app tasks only.
 * Hard no-money / OTP policy checks still run first and cannot be bypassed.
 */
object SimpleTaskGuard {
    const val OFFLINE_MAX_STEPS = 8
    const val MAX_GOAL_CHARS = 180

    private val complexTaskPatterns = listOf(
        Regex("""\b(compare|research|summarize\s+the\s+web|scrape|bulk|all\s+emails|every\s+contact|multi[- ]step|spreadsheet|code|script|deploy|compile)\b""", RegexOption.IGNORE_CASE),
        Regex("""\b(then\s+open|after\s+that|and\s+also|switch\s+between|copy\s+from\s+.+\s+to)\b""", RegexOption.IGNORE_CASE),
    )

    fun checkOfflineEligibility(
        goal: String,
        policy: PolicyGate,
        allowedApps: Collection<String>,
    ): PolicyResult {
        val intake = policy.checkIntake(goal)
        if (intake.decision != PolicyDecision.ALLOW) {
            return intake
        }
        val cleaned = goal.trim()
        if (cleaned.length > MAX_GOAL_CHARS) {
            return PolicyResult(
                PolicyDecision.DENY,
                "offline_too_complex",
                "Offline mode supports short, simple tasks only (<= $MAX_GOAL_CHARS characters). Use Connected mode for complex tasks.",
            )
        }
        if (allowedApps.size > 1) {
            return PolicyResult(
                PolicyDecision.DENY,
                "offline_single_app_only",
                "Offline mode allows at most 1 app per task for reliability on Gemma 4 E2B. Select 1 app or switch to Connected mode.",
            )
        }
        if (complexTaskPatterns.any { it.containsMatchIn(cleaned) }) {
            return PolicyResult(
                PolicyDecision.DENY,
                "offline_too_complex",
                "Offline mode is for simple single-app tasks only. Connect to your PC for multi-app or complex reasoning tasks.",
            )
        }
        return PolicyResult(
            PolicyDecision.ALLOW,
            null,
            "Eligible for offline mode (max $OFFLINE_MAX_STEPS steps).",
        )
    }
}
