package com.assistant.personal

import com.assistant.personal.offline.SimpleTaskGuard
import com.assistant.personal.policy.PolicyConfig
import com.assistant.personal.policy.PolicyDecision
import com.assistant.personal.policy.PolicyGate
import com.assistant.personal.storage.MemoryGuard
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test
import java.io.File

class OfflineGuardTest {
    private fun gate(): PolicyGate {
        val prop = System.getProperty("shared.policy.dir")
        val dir = if (!prop.isNullOrBlank()) File(prop) else File("../policy")
        val cfg = PolicyConfig.fromJson(File(dir, "policy.json").readText(Charsets.UTF_8))
        return PolicyGate(cfg, userAllowlistApps = listOf("com.example.notes", "com.example.clock"))
    }

    @Test
    fun simpleSingleAppGoalAllowedOffline() {
        val res = SimpleTaskGuard.checkOfflineEligibility(
            goal = "Open Notes and tap New note",
            policy = gate(),
            allowedApps = listOf("com.example.notes"),
        )
        assertEquals(PolicyDecision.ALLOW, res.decision)
        assertEquals(8, SimpleTaskGuard.OFFLINE_MAX_STEPS)
    }

    @Test
    fun financialGoalRefusedOffline() {
        val res = SimpleTaskGuard.checkOfflineEligibility(
            goal = "Send ₹500 to Ravi",
            policy = gate(),
            allowedApps = listOf("com.example.notes"),
        )
        assertEquals(PolicyDecision.DENY, res.decision)
        assertEquals("financial_intake", res.rule)
    }

    @Test
    fun multiAppAndComplexGoalsRejectedOffline() {
        val multi = SimpleTaskGuard.checkOfflineEligibility(
            goal = "Open Notes",
            policy = gate(),
            allowedApps = listOf("com.example.notes", "com.example.clock"),
        )
        assertEquals(PolicyDecision.DENY, multi.decision)
        assertEquals("offline_single_app_only", multi.rule)

        val complex = SimpleTaskGuard.checkOfflineEligibility(
            goal = "Research laptops and compare prices",
            policy = gate(),
            allowedApps = listOf("com.example.notes"),
        )
        assertEquals(PolicyDecision.DENY, complex.decision)
        assertEquals("offline_too_complex", complex.rule)
    }

    @Test
    fun androidMemoryGuardBlocksSecrets() {
        assertEquals("otp", MemoryGuard.detectSecret("Your OTP is 445566"))
        assertEquals("pin", MemoryGuard.detectSecret("My UPI PIN is 1234"))
        assertEquals("password", MemoryGuard.detectSecret("password: hiddenValue"))
        assertNotNull(MemoryGuard.detectSecret("4111 1111 1111 1111"))
        assertNull(MemoryGuard.detectSecret("I prefer dark mode"))
        assertNull(MemoryGuard.detectSecret("Delivery PIN code is 560001"))
    }
}
