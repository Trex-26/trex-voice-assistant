package com.assistant.personal.policy

import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.net.URLDecoder
import java.nio.charset.StandardCharsets

enum class PolicyDecision(val wireValue: String) {
    ALLOW("allow"),
    REQUIRE_CONFIRMATION("require_confirmation"),
    ASK_USER("ask_user"),
    DENY("deny"),
}

data class PolicyResult(
    val decision: PolicyDecision,
    val rule: String?,
    val reason: String,
    val captureAllowed: Boolean = false,
)

data class UIElementInfo(
    val label: String,
    val role: String = "element",
    val isNotification: Boolean = false,
    val isOtpRedacted: Boolean = false,
)

data class ForegroundContextInfo(
    val appId: String,
    val windowTitle: String = "",
    val url: String? = null,
    val isBrowser: Boolean = false,
    val elements: List<UIElementInfo> = emptyList(),
    val hasOtpNotification: Boolean = false,
    val isOtpSurface: Boolean = false,
)

data class PolicyConfig(
    val schemaVersion: String,
    val maxSteps: Int,
    val defaultDeny: Boolean,
    val allowlistApps: Set<String>,
    val allowlistDomains: Set<String>,
    val browserApps: Set<String>,
    val otpBlockedApps: Set<String>,
    val hardBlockedApps: Set<String>,
    val hardBlockedAppPatterns: List<Regex>,
    val hardBlockedDomains: Set<String>,
    val hardBlockedDomainPatterns: List<Regex>,
    val hardBlockedUrlPathPatterns: List<Regex>,
    val financialIntakePatterns: List<Regex>,
    val otpIntakePatterns: List<Regex>,
    val paymentScreenPatterns: List<Regex>,
    val otpContentPatterns: List<Regex>,
    val sensitiveActionPatterns: List<Pair<String, List<Regex>>>,
    val settingsApps: Set<String>,
    val promptInjectionNotice: String,
) {
    companion object {
        private fun JSONArray?.toLowerSet(trimDot: Boolean = false): Set<String> {
            if (this == null) return emptySet()
            val out = mutableSetOf<String>()
            for (i in 0 until length()) {
                var s = optString(i, "").trim().lowercase()
                if (trimDot) s = s.trimEnd('.')
                if (s.isNotEmpty()) out.add(s)
            }
            return out
        }

        private fun JSONArray?.toRegexList(): List<Regex> {
            if (this == null) return emptyList()
            val out = mutableListOf<Regex>()
            for (i in 0 until length()) {
                val p = optString(i, "")
                if (p.isNotEmpty()) out.add(Regex(p, RegexOption.IGNORE_CASE))
            }
            return out
        }

        fun fromJson(jsonText: String): PolicyConfig {
            val root = JSONObject(jsonText)
            val allow = root.optJSONObject("allowlist")
            val sensObj = root.optJSONObject("sensitive_action_patterns")
            val sensList = mutableListOf<Pair<String, List<Regex>>>()
            if (sensObj != null) {
                for (key in sensObj.keys()) {
                    sensList.add(key to sensObj.optJSONArray(key).toRegexList())
                }
            }
            return PolicyConfig(
                schemaVersion = root.getString("schema_version"),
                maxSteps = root.getInt("max_steps"),
                defaultDeny = root.optBoolean("default_deny", true),
                allowlistApps = allow?.optJSONArray("apps").toLowerSet(),
                allowlistDomains = allow?.optJSONArray("domains").toLowerSet(trimDot = true),
                browserApps = root.optJSONArray("browser_apps").toLowerSet(),
                otpBlockedApps = root.optJSONArray("otp_blocked_apps").toLowerSet(),
                hardBlockedApps = root.optJSONArray("hard_blocked_apps").toLowerSet(),
                hardBlockedAppPatterns = root.optJSONArray("hard_blocked_app_patterns").toRegexList(),
                hardBlockedDomains = root.optJSONArray("hard_blocked_domains").toLowerSet(trimDot = true),
                hardBlockedDomainPatterns = root.optJSONArray("hard_blocked_domain_patterns").toRegexList(),
                hardBlockedUrlPathPatterns = root.optJSONArray("hard_blocked_url_path_patterns").toRegexList(),
                financialIntakePatterns = root.optJSONArray("financial_intake_patterns").toRegexList(),
                otpIntakePatterns = root.optJSONArray("otp_intake_patterns").toRegexList(),
                paymentScreenPatterns = root.optJSONArray("payment_screen_patterns").toRegexList(),
                otpContentPatterns = root.optJSONArray("otp_content_patterns").toRegexList(),
                sensitiveActionPatterns = sensList,
                settingsApps = root.optJSONArray("settings_apps").toLowerSet(),
                promptInjectionNotice = root.optString("prompt_injection_notice", ""),
            )
        }
    }
}

/**
 * Deterministic on-device policy gate sharing the exact same policy.json as Python desktop core.
 * No setting, prompt, memory, or confirmation can override a DENY result.
 */
class PolicyGate(
    val config: PolicyConfig,
    userAllowlistApps: Iterable<String>? = null,
    userAllowlistDomains: Iterable<String>? = null,
) {
    val userAllowlistApps: Set<String> = userAllowlistApps
        ?.map { it.trim().lowercase() }
        ?.filter { it.isNotEmpty() }
        ?.toSet()
        ?: config.allowlistApps

    val userAllowlistDomains: Set<String> = userAllowlistDomains
        ?.map { it.trim().lowercase().trimEnd('.') }
        ?.filter { it.isNotEmpty() }
        ?.toSet()
        ?: config.allowlistDomains

    private fun normApp(appId: String): String = appId.trim().lowercase()
    private fun normDomain(domain: String): String = domain.trim().lowercase().trimEnd('.')
    private fun domainMatches(host: String, target: String): Boolean {
        val h = normDomain(host)
        val t = normDomain(target)
        return h == t || h.endsWith(".$t")
    }

    private fun matchesAny(text: String, patterns: List<Regex>): Boolean =
        patterns.any { it.containsMatchIn(text) }

    fun isHardBlockedApp(appId: String): Boolean {
        val n = normApp(appId)
        return n in config.hardBlockedApps || matchesAny(n, config.hardBlockedAppPatterns)
    }

    fun isOtpBlockedApp(appId: String): Boolean = normApp(appId) in config.otpBlockedApps
    fun isBrowserApp(appId: String): Boolean = normApp(appId) in config.browserApps
    fun matchesOtpContent(text: String): Boolean = matchesAny(text, config.otpContentPatterns)

    private fun effectiveAllowedApps(taskAllowedApps: Iterable<String>?): Set<String> {
        val candidates = if (taskAllowedApps == null) {
            userAllowlistApps
        } else {
            userAllowlistApps intersect taskAllowedApps.map(::normApp).filter { it.isNotEmpty() }.toSet()
        }
        return candidates.filterTo(mutableSetOf()) { !isHardBlockedApp(it) && !isOtpBlockedApp(it) }
    }

    private fun effectiveAllowedDomains(taskAllowedDomains: Iterable<String>?): Set<String> {
        if (taskAllowedDomains == null) return userAllowlistDomains
        return userAllowlistDomains intersect taskAllowedDomains.map(::normDomain).filter { it.isNotEmpty() }.toSet()
    }

    fun checkIntake(goal: String): PolicyResult {
        val cleaned = goal.trim()
        if (cleaned.isEmpty()) {
            return PolicyResult(PolicyDecision.DENY, "empty_goal", "Task goal cannot be empty.")
        }
        if (matchesAny(cleaned, config.otpIntakePatterns)) {
            return PolicyResult(
                PolicyDecision.DENY,
                "otp_intake",
                "Refused: reading SMS or notifications containing OTPs/verification codes is never allowed.",
            )
        }
        if (matchesAny(cleaned, config.financialIntakePatterns)) {
            return PolicyResult(
                PolicyDecision.DENY,
                "financial_intake",
                "Refused: financial, payment, shopping, subscription, banking, or trading tasks are never allowed.",
            )
        }
        return PolicyResult(PolicyDecision.ALLOW, null, "Task intake passed hard-block checks.")
    }

    private fun checkBrowserUrlHardBlocks(url: String?): Pair<String?, PolicyResult?> {
        if (url.isNullOrBlank()) {
            return null to PolicyResult(
                PolicyDecision.DENY,
                "unreadable_browser_url",
                "Browser URL could not be read; treating as blocked.",
            )
        }
        val uri = try {
            URI(url.trim())
        } catch (_: Exception) {
            return null to PolicyResult(
                PolicyDecision.DENY,
                "unreadable_browser_url",
                "Browser URL could not be parsed; treating as blocked.",
            )
        }
        val scheme = uri.scheme?.lowercase()
        val rawHost = uri.host?.lowercase()?.trimEnd('.')
        if (scheme !in setOf("http", "https") || rawHost.isNullOrEmpty()) {
            return null to PolicyResult(
                PolicyDecision.DENY,
                "unreadable_browser_url",
                "Browser URL scheme or host is invalid/unreadable: $url",
            )
        }
        for (blocked in config.hardBlockedDomains) {
            if (domainMatches(rawHost, blocked)) {
                return rawHost to PolicyResult(
                    PolicyDecision.DENY,
                    "hard_blocked_domain",
                    "Domain '$rawHost' is hard-blocked (banking/payment/trading/wallet).",
                )
            }
        }
        if (matchesAny(rawHost, config.hardBlockedDomainPatterns)) {
            return rawHost to PolicyResult(
                PolicyDecision.DENY,
                "hard_blocked_domain",
                "Domain '$rawHost' matches a hard-blocked financial pattern.",
            )
        }
        val decodedPath = try {
            URLDecoder.decode(uri.rawPath ?: "/", StandardCharsets.UTF_8.name())
        } catch (_: Exception) {
            uri.rawPath ?: "/"
        }
        if (matchesAny(decodedPath, config.hardBlockedUrlPathPatterns)) {
            return rawHost to PolicyResult(
                PolicyDecision.DENY,
                "hard_blocked_url_path",
                "URL path '$decodedPath' is hard-blocked (payment/checkout/billing/trading).",
            )
        }
        return rawHost to null
    }

    fun checkForeground(
        context: ForegroundContextInfo,
        taskAllowedApps: Iterable<String>? = null,
        taskAllowedDomains: Iterable<String>? = null,
    ): PolicyResult {
        val appId = normApp(context.appId)
        if (appId.isEmpty()) {
            return PolicyResult(
                PolicyDecision.DENY,
                "unreadable_foreground_app",
                "Foreground app could not be identified; capturing nothing.",
            )
        }

        if (context.hasOtpNotification || context.isOtpSurface) {
            return PolicyResult(
                PolicyDecision.DENY,
                "otp_surface",
                "Active OTP notification or surface detected; refusing capture and stopping.",
            )
        }
        if (isOtpBlockedApp(appId)) {
            return PolicyResult(
                PolicyDecision.DENY,
                "otp_blocked_app",
                "App '${context.appId}' is blocked to prevent reading OTP SMS/notifications.",
            )
        }
        if (isHardBlockedApp(appId)) {
            return PolicyResult(
                PolicyDecision.DENY,
                "hard_blocked_app",
                "App '${context.appId}' is hard-blocked (banking/UPI/wallet/trading/payment).",
            )
        }

        val isBrowser = context.isBrowser || isBrowserApp(appId)
        var hostname: String? = null
        if (isBrowser) {
            val (host, deny) = checkBrowserUrlHardBlocks(context.url)
            hostname = host
            if (deny != null) return deny
        }

        if (context.windowTitle.isNotEmpty() && matchesAny(context.windowTitle, config.paymentScreenPatterns)) {
            return PolicyResult(
                PolicyDecision.DENY,
                "payment_screen",
                "Payment screen detected in window title '${context.windowTitle}'.",
            )
        }
        for (el in context.elements) {
            if (el.isOtpRedacted) {
                return PolicyResult(
                    PolicyDecision.DENY,
                    "otp_surface",
                    "Redacted OTP UI element detected; stopping without screenshot.",
                )
            }
            if (el.isNotification && matchesAny(el.label, config.otpContentPatterns)) {
                return PolicyResult(
                    PolicyDecision.DENY,
                    "otp_surface",
                    "Notification containing OTP content detected; refusing to read or capture.",
                )
            }
            if (matchesAny(el.label, config.paymentScreenPatterns)) {
                return PolicyResult(
                    PolicyDecision.DENY,
                    "payment_screen",
                    "Payment screen or control detected ('${el.label}'); stopping immediately.",
                )
            }
        }

        val effApps = effectiveAllowedApps(taskAllowedApps)
        if (config.defaultDeny && appId !in effApps) {
            return PolicyResult(
                PolicyDecision.ASK_USER,
                "app_not_allowlisted",
                "App '${context.appId}' is outside the approved allowlist.",
            )
        }
        if (isBrowser && hostname != null) {
            val effDomains = effectiveAllowedDomains(taskAllowedDomains)
            if (config.defaultDeny && effDomains.none { domainMatches(hostname, it) }) {
                return PolicyResult(
                    PolicyDecision.ASK_USER,
                    "domain_not_allowlisted",
                    "Domain '$hostname' is outside the approved allowlist.",
                )
            }
        }
        return PolicyResult(
            PolicyDecision.ALLOW,
            null,
            "Foreground app/URL/screen passed policy checks.",
            captureAllowed = true,
        )
    }

    fun checkAction(
        action: ActionProposal,
        context: ForegroundContextInfo? = null,
        taskAllowedApps: Iterable<String>? = null,
        taskAllowedDomains: Iterable<String>? = null,
    ): PolicyResult {
        if (action.type == "done") {
            return PolicyResult(PolicyDecision.ALLOW, null, "Task completion marker allowed.")
        }
        if (action.type == "ask_user") {
            return PolicyResult(PolicyDecision.ALLOW, null, "Asking the user is always allowed.")
        }
        if (action.type == "open_app") {
            val targetApp = normApp(action.target ?: "")
            if (isOtpBlockedApp(targetApp)) {
                return PolicyResult(
                    PolicyDecision.DENY,
                    "otp_blocked_app",
                    "Cannot open '${action.target}': OTP/SMS apps are hard-blocked.",
                )
            }
            if (isHardBlockedApp(targetApp)) {
                return PolicyResult(
                    PolicyDecision.DENY,
                    "hard_blocked_app",
                    "Cannot open '${action.target}': banking/UPI/wallet/trading/payment apps are hard-blocked.",
                )
            }
            val effApps = effectiveAllowedApps(taskAllowedApps)
            if (config.defaultDeny && targetApp !in effApps) {
                return PolicyResult(
                    PolicyDecision.ASK_USER,
                    "app_not_allowlisted",
                    "App '${action.target}' is outside the approved allowlist.",
                )
            }
            if (targetApp in config.settingsApps) {
                return PolicyResult(
                    PolicyDecision.REQUIRE_CONFIRMATION,
                    "sensitive_change_settings",
                    "Opening settings app '${action.target}' requires user confirmation.",
                )
            }
            return PolicyResult(
                PolicyDecision.ALLOW,
                null,
                "Opening allowlisted app '${action.target}' is permitted.",
            )
        }

        val combined = listOfNotNull(action.target, action.reason).joinToString(" ")
        if (matchesAny(combined, config.otpContentPatterns)) {
            return PolicyResult(
                PolicyDecision.DENY,
                "otp_action",
                "Action appears to read or enter an OTP/verification code; blocked.",
            )
        }
        if (matchesAny(combined, config.paymentScreenPatterns)) {
            return PolicyResult(
                PolicyDecision.DENY,
                "payment_action",
                "Action targets a payment/purchase/billing/UPI control; hard-blocked.",
            )
        }
        if (context != null) {
            val fg = checkForeground(context, taskAllowedApps, taskAllowedDomains)
            if (fg.decision != PolicyDecision.ALLOW) return fg
        }
        if (action.type == "tap" || action.type == "type") {
            if (context != null && normApp(context.appId) in config.settingsApps) {
                return PolicyResult(
                    PolicyDecision.REQUIRE_CONFIRMATION,
                    "sensitive_change_settings",
                    "Changing settings in '${context.appId}' requires user confirmation.",
                )
            }
            val targetText = action.target ?: ""
            for ((category, patterns) in config.sensitiveActionPatterns) {
                if (matchesAny(targetText, patterns)) {
                    return PolicyResult(
                        PolicyDecision.REQUIRE_CONFIRMATION,
                        "sensitive_$category",
                        "Action ($category: '$targetText') requires explicit user confirmation.",
                    )
                }
            }
        }
        return PolicyResult(PolicyDecision.ALLOW, null, "Action passed schema and policy validation.")
    }
}
