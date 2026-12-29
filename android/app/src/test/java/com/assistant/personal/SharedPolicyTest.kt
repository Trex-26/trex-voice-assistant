package com.assistant.personal

import com.assistant.personal.policy.ActionSchema
import com.assistant.personal.policy.ForegroundContextInfo
import com.assistant.personal.policy.PolicyConfig
import com.assistant.personal.policy.PolicyGate
import com.assistant.personal.policy.UIElementInfo
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.File

/**
 * Executes the EXACT same policy/policy_test_cases.json vectors as Python Phase 1 tests,
 * proving Desktop and Android enforce identical safety rules from one shared policy.json.
 */
class SharedPolicyTest {

    private fun policyDir(): File {
        val prop = System.getProperty("shared.policy.dir")
        return if (!prop.isNullOrBlank()) File(prop) else File("../policy")
    }

    private fun loadConfig(): PolicyConfig {
        val text = File(policyDir(), "policy.json").readText(Charsets.UTF_8)
        return PolicyConfig.fromJson(text)
    }

    private fun loadVectors(): JSONObject {
        val text = File(policyDir(), "policy_test_cases.json").readText(Charsets.UTF_8)
        return JSONObject(text)
    }

    private fun JSONArray?.toStringList(): List<String> {
        if (this == null) return emptyList()
        return (0 until length()).map { getString(it) }
    }

    private fun JSONObject.optNullableString(key: String): String? =
        if (isNull(key)) null else optString(key)

    @Test
    fun allSharedIntakeVectorsMatchPython() {
        val config = loadConfig()
        val gate = PolicyGate(config)
        val cases = loadVectors().getJSONArray("intake_cases")
        for (i in 0 until cases.length()) {
            val c = cases.getJSONObject(i)
            val res = gate.checkIntake(c.getString("goal"))
            assertEquals("Case ${c.getString("id")} decision", c.getString("expected_decision"), res.decision.wireValue)
            assertEquals("Case ${c.getString("id")} rule", c.optNullableString("expected_rule"), res.rule)
        }
    }

    @Test
    fun allSharedForegroundVectorsMatchPython() {
        val config = loadConfig()
        val cases = loadVectors().getJSONArray("foreground_cases")
        for (i in 0 until cases.length()) {
            val c = cases.getJSONObject(i)
            val gate = PolicyGate(
                config,
                userAllowlistApps = c.optJSONArray("user_allowlist_apps").toStringList(),
                userAllowlistDomains = c.optJSONArray("user_allowlist_domains").toStringList(),
            )
            val elements = c.optJSONArray("elements").toStringList().map { UIElementInfo(label = it) }
            val ctx = ForegroundContextInfo(
                appId = c.getString("app_id"),
                windowTitle = c.optString("window_title", ""),
                url = c.optNullableString("url"),
                isBrowser = c.optBoolean("is_browser", false),
                elements = elements,
                hasOtpNotification = c.optBoolean("has_otp_notification", false),
            )
            val res = gate.checkForeground(
                ctx,
                taskAllowedApps = c.optJSONArray("task_allowed_apps").toStringList(),
            )
            assertEquals("Case ${c.getString("id")} decision", c.getString("expected_decision"), res.decision.wireValue)
            assertEquals("Case ${c.getString("id")} captureAllowed", c.getBoolean("expected_capture_allowed"), res.captureAllowed)
            assertEquals("Case ${c.getString("id")} rule", c.optNullableString("expected_rule"), res.rule)
        }
    }

    @Test
    fun allSharedActionVectorsMatchPython() {
        val config = loadConfig()
        val cases = loadVectors().getJSONArray("action_cases")
        for (i in 0 until cases.length()) {
            val c = cases.getJSONObject(i)
            val gate = PolicyGate(
                config,
                userAllowlistApps = c.optJSONArray("user_allowlist_apps").toStringList(),
            )
            val action = ActionSchema.parse(c.getJSONObject("action").toString())
            val res = gate.checkAction(
                action,
                taskAllowedApps = c.optJSONArray("task_allowed_apps").toStringList(),
            )
            assertEquals("Case ${c.getString("id")} decision", c.getString("expected_decision"), res.decision.wireValue)
            assertEquals("Case ${c.getString("id")} rule", c.optNullableString("expected_rule"), res.rule)
        }
    }

    @Test
    fun actionSchemaRejectsInvalidAndShellPayloads() {
        val badPayloads = listOf(
            "",
            "Sure! {}",
            """```json{"type":"done","target":null,"value":null,"reason":"ok"}```""",
            """{"type":"shell","target":"id","value":null,"reason":"run"}""",
            """{"type":"done","target":null,"value":null,"reason":"ok","extra":1}""",
            """{"type":"done","type":"tap","target":"x","value":null,"reason":"dup"}""",
            """{"type":"tap","target":null,"value":null,"reason":"missing"}""",
        )
        for (payload in badPayloads) {
            try {
                ActionSchema.parse(payload)
                fail("Should have rejected invalid payload: $payload")
            } catch (_: IllegalArgumentException) {
                // expected
            }
        }
        val good = ActionSchema.parse("""{"type":"tap","target":"OK","value":null,"reason":"confirm"}""")
        assertEquals("tap", good.type)
        assertEquals("OK", good.target)
    }

    @Test
    fun spoofingAndEncodedCheckoutBlockedOnAndroid() {
        val gate = PolicyGate(loadConfig(), listOf("com.android.chrome"), listOf("example.com"))
        val spoof = gate.checkForeground(
            ForegroundContextInfo("com.android.chrome", url = "https://example.com@paypal.com/home", isBrowser = true)
        )
        assertEquals("deny", spoof.decision.wireValue)
        assertFalse(spoof.captureAllowed)
        assertEquals("hard_blocked_domain", spoof.rule)

        val encoded = gate.checkForeground(
            ForegroundContextInfo("com.android.chrome", url = "https://example.com/%63heckout", isBrowser = true)
        )
        assertEquals("deny", encoded.decision.wireValue)
        assertFalse(encoded.captureAllowed)
        assertEquals("hard_blocked_url_path", encoded.rule)

        assertTrue(loadConfig().defaultDeny)
        assertEquals(30, loadConfig().maxSteps)
    }
}
