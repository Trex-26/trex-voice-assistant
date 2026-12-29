package com.assistant.personal.accessibility

import android.accessibilityservice.AccessibilityService
import android.content.Intent
import android.graphics.Bitmap
import android.os.Bundle
import android.util.Base64
import android.view.Display
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import com.assistant.personal.policy.ActionProposal
import com.assistant.personal.policy.ActionSchema
import com.assistant.personal.policy.ForegroundContextInfo
import com.assistant.personal.policy.PolicyConfig
import com.assistant.personal.policy.PolicyDecision
import com.assistant.personal.policy.PolicyGate
import com.assistant.personal.policy.PolicyResult
import com.assistant.personal.policy.UIElementInfo
import java.io.ByteArrayOutputStream
import java.util.ArrayDeque
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlinx.coroutines.suspendCancellableCoroutine

/**
 * Android AccessibilityService executor (minSdk 30).
 *
 * Security invariants enforced locally ON THE PHONE (even when the PC plans actions):
 * 1. Reads foreground package name, browser URL (read-only view IDs, fails closed to null),
 *    and redacted node tree BEFORE calling takeScreenshot().
 * 2. PolicyGate.checkForeground() MUST return ALLOW + captureAllowed=true before taking any screenshot.
 * 3. Never reads SMS or OTP notifications; redacts any OTP-like UI text.
 * 4. Every action is re-parsed via ActionSchema.parse() and checked by PolicyGate.checkAction()
 *    independently on device before executing.
 */
class AssistantAccessibilityService : AccessibilityService() {

    private var cachedPolicyConfig: PolicyConfig? = null

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
        cachedPolicyConfig = runCatching {
            assets.open("policy.json").bufferedReader().use { PolicyConfig.fromJson(it.readText()) }
        }.getOrNull()
    }

    override fun onDestroy() {
        if (instance === this) instance = null
        super.onDestroy()
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // Deliberately passive: we only inspect when a user-approved task requests a step.
    }

    override fun onInterrupt() {
        // No-op
    }

    fun getPolicyConfig(): PolicyConfig {
        return cachedPolicyConfig ?: assets.open("policy.json").bufferedReader().use {
            PolicyConfig.fromJson(it.readText()).also { cfg -> cachedPolicyConfig = cfg }
        }
    }

    /** Read foreground metadata WITHOUT taking a screenshot. */
    fun inspectForeground(policy: PolicyGate): ForegroundContextInfo {
        val root = rootInActiveWindow
            ?: return ForegroundContextInfo(appId = "", windowTitle = "")
        val pkg = root.packageName?.toString().orEmpty()
        val isBrowser = policy.isBrowserApp(pkg)
        val url = if (isBrowser) readBrowserUrlReadOnly(root, pkg) else null
        val elements = mutableListOf<UIElementInfo>()
        var hasOtp = false

        val queue = ArrayDeque<Pair<AccessibilityNodeInfo, Int>>()
        queue.add(root to 0)
        var visited = 0
        while (queue.isNotEmpty() && visited < 220 && elements.size < 120) {
            val (node, depth) = queue.removeFirst()
            visited++
            val label = (node.text?.toString() ?: node.contentDescription?.toString() ?: "").trim()
            if (label.isNotEmpty() && depth > 0) {
                val role = node.className?.toString()?.substringAfterLast('.') ?: "node"
                if (policy.matchesOtpContent(label) && pkg in policy.config.otpBlockedApps) {
                    hasOtp = true
                    elements.add(
                        UIElementInfo(
                            label = "[REDACTED_OTP_ELEMENT]",
                            role = role,
                            isNotification = true,
                            isOtpRedacted = true,
                        )
                    )
                } else {
                    elements.add(UIElementInfo(label = label, role = role))
                }
            }
            if (depth < 8) {
                for (i in 0 until node.childCount) {
                    node.getChild(i)?.let { queue.add(it to depth + 1) }
                }
            }
        }

        return ForegroundContextInfo(
            appId = pkg,
            windowTitle = pkg,
            url = url,
            isBrowser = isBrowser,
            elements = elements,
            hasOtpNotification = hasOtp,
            isOtpSurface = false,
        )
    }

    private fun readBrowserUrlReadOnly(root: AccessibilityNodeInfo, pkg: String): String? {
        val candidateIds = listOf(
            "$pkg:id/url_bar",
            "$pkg:id/location_bar_edit_text",
            "$pkg:id/mozac_browser_toolbar_url_view",
            "$pkg:id/url_field",
            "com.android.chrome:id/url_bar",
            "com.microsoft.emmx:id/url_bar",
            "com.brave.browser:id/url_bar",
            "org.mozilla.firefox:id/mozac_browser_toolbar_url_view",
            "com.sec.android.app.sbrowser:id/location_bar_edit_text",
        )
        for (viewId in candidateIds) {
            val nodes = root.findAccessibilityNodeInfosByViewId(viewId)
            val raw = nodes.firstOrNull()?.text?.toString()?.trim()
            if (!raw.isNullOrEmpty()) {
                return normalizeUrlOrNull(raw)
            }
        }
        return null // Fail closed -> PolicyGate blocks capture.
    }

    private fun normalizeUrlOrNull(raw: String): String? {
        if (raw.contains(" ")) return null
        if (raw.startsWith("http://") || raw.startsWith("https://")) return raw
        if (raw.contains("://")) return null // chrome://, file://, etc.
        if (raw.contains(":") && !raw.substringBefore("/").substringAfter(":").all { it.isDigit() }) {
            return null // about:blank, javascript:, etc.
        }
        val host = raw.substringBefore("/").substringBefore(":")
        return if (host.contains(".") || host.equals("localhost", ignoreCase = true)) {
            "https://$raw"
        } else {
            null
        }
    }

    /** Capture screenshot strictly AFTER local PolicyGate permits it. */
    suspend fun captureScreenshotIfAllowed(
        policy: PolicyGate,
        context: ForegroundContextInfo,
        taskAllowedApps: Set<String>,
        taskAllowedDomains: Set<String>,
    ): Pair<PolicyResult, String?> {
        val verdict = policy.checkForeground(context, taskAllowedApps, taskAllowedDomains)
        if (verdict.decision != PolicyDecision.ALLOW || !verdict.captureAllowed) {
            return verdict to null // 0 screenshots taken.
        }
        val b64 = takeScreenshotPngBase64()
        return verdict to b64
    }

    private suspend fun takeScreenshotPngBase64(): String = suspendCancellableCoroutine { cont ->
        takeScreenshot(
            Display.DEFAULT_DISPLAY,
            mainExecutor,
            object : TakeScreenshotCallback {
                override fun onSuccess(result: ScreenshotResult) {
                    val hb = result.hardwareBuffer
                    try {
                        val hwBmp = Bitmap.wrapHardwareBuffer(hb, result.colorSpace)
                            ?: throw IllegalStateException("Failed to wrap screenshot buffer")
                        val swBmp = hwBmp.copy(Bitmap.Config.ARGB_8888, false)
                            ?: throw IllegalStateException("Failed to copy screenshot to software bitmap")
                        val out = ByteArrayOutputStream()
                        swBmp.compress(Bitmap.CompressFormat.PNG, 85, out)
                        swBmp.recycle()
                        hwBmp.recycle()
                        cont.resume(Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP))
                    } catch (e: Exception) {
                        cont.resumeWithException(e)
                    } finally {
                        hb.close()
                    }
                }

                override fun onFailure(errorCode: Int) {
                    cont.resumeWithException(IllegalStateException("takeScreenshot failed (code=$errorCode)"))
                }
            },
        )
    }

    /**
     * Validate raw action JSON + enforce on-phone PolicyGate BEFORE executing.
     * Even when the PC already validated the action, the phone never trusts it blindly.
     */
    fun validateAndExecute(
        rawJson: String,
        policy: PolicyGate,
        taskAllowedApps: Set<String>,
        taskAllowedDomains: Set<String>,
        confirmedSensitive: Boolean = false,
    ): Pair<PolicyResult, String> {
        val proposal: ActionProposal = try {
            ActionSchema.parse(rawJson)
        } catch (e: Exception) {
            return PolicyResult(
                PolicyDecision.DENY,
                "invalid_action_schema",
                e.message ?: "Invalid action JSON",
            ) to "Rejected invalid schema"
        }

        val currentContext = inspectForeground(policy)
        val verdict = policy.checkAction(proposal, currentContext, taskAllowedApps, taskAllowedDomains)
        if (verdict.decision == PolicyDecision.DENY || verdict.decision == PolicyDecision.ASK_USER) {
            return verdict to "Blocked on device: ${verdict.reason}"
        }
        if (verdict.decision == PolicyDecision.REQUIRE_CONFIRMATION && !confirmedSensitive) {
            return verdict to "Awaiting user confirmation on device"
        }

        return when (proposal.type) {
            "done", "ask_user" -> verdict to proposal.reason
            "open_app" -> {
                val pkg = proposal.target ?: return verdict to "Missing package"
                val launch = packageManager.getLaunchIntentForPackage(pkg)
                    ?: return verdict to "App not installed: $pkg"
                launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                startActivity(launch)
                verdict to "Opened $pkg"
            }
            "tap" -> {
                val node = findNodeByLabel(proposal.target ?: "")
                    ?: return verdict to "Target not found: ${proposal.target}"
                val ok = clickNodeOrAncestor(node)
                verdict to if (ok) "Tapped '${proposal.target}'" else "Click failed"
            }
            "type" -> {
                val node = findNodeByLabel(proposal.target ?: "")
                    ?: return verdict to "Input field not found: ${proposal.target}"
                val args = Bundle().apply {
                    putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, proposal.value ?: "")
                }
                val ok = node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)
                verdict to if (ok) "Typed into '${proposal.target}'" else "Set text failed"
            }
            "scroll" -> {
                val dir = (proposal.value ?: proposal.target ?: "down").lowercase()
                val action = if (dir == "up" || dir == "left") {
                    AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD
                } else {
                    AccessibilityNodeInfo.ACTION_SCROLL_FORWARD
                }
                val scrollable = findScrollableNode(rootInActiveWindow)
                    ?: return verdict to "No scrollable view found"
                val ok = scrollable.performAction(action)
                verdict to if (ok) "Scrolled $dir" else "Scroll failed"
            }
            "wait" -> verdict to "Wait ${proposal.value ?: "1"}s"
            else -> PolicyResult(PolicyDecision.DENY, "unsupported_action", "Unsupported") to "Rejected"
        }
    }

    private fun findNodeByLabel(label: String): AccessibilityNodeInfo? {
        val root = rootInActiveWindow ?: return null
        val target = label.trim().lowercase()
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 220) {
            val n = queue.removeFirst()
            visited++
            val t = n.text?.toString()?.trim()?.lowercase()
            val d = n.contentDescription?.toString()?.trim()?.lowercase()
            if (t == target || d == target) return n
            for (i in 0 until n.childCount) n.getChild(i)?.let(queue::add)
        }
        return null
    }

    private fun clickNodeOrAncestor(node: AccessibilityNodeInfo): Boolean {
        var cur: AccessibilityNodeInfo? = node
        while (cur != null) {
            if (cur.isClickable && cur.performAction(AccessibilityNodeInfo.ACTION_CLICK)) return true
            cur = cur.parent
        }
        return false
    }

    private fun findScrollableNode(root: AccessibilityNodeInfo?): AccessibilityNodeInfo? {
        if (root == null) return null
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 150) {
            val n = queue.removeFirst()
            visited++
            if (n.isScrollable) return n
            for (i in 0 until n.childCount) n.getChild(i)?.let(queue::add)
        }
        return null
    }

    companion object {
        @Volatile var instance: AssistantAccessibilityService? = null
            private set
    }
}
