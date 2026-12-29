package com.assistant.personal.storage

/** Blocks saving passwords, OTPs, PINs, CVVs, card numbers, and API keys in Android memory. */
object MemoryGuard {
    private val otpPatterns = listOf(
        Regex("""\botp\b""", RegexOption.IGNORE_CASE),
        Regex("""\bone[-\s]?time\s+(password|pin|code)\b""", RegexOption.IGNORE_CASE),
        Regex("""\bverification\s+code\b""", RegexOption.IGNORE_CASE),
        Regex("""\bsecurity\s+code\b""", RegexOption.IGNORE_CASE),
        Regex("""\b(2fa|mfa)\s+(code|pin|secret|backup)\b""", RegexOption.IGNORE_CASE),
    )
    private val passwordPatterns = listOf(
        Regex("""\b(password|passphrase|passwd|pwd)\b\s*[:=]\s*\S+""", RegexOption.IGNORE_CASE),
        Regex("""\b(password|passphrase|passwd|pwd)\s+(is|was|are)\s+\S+""", RegexOption.IGNORE_CASE),
        Regex("""\bmy\s+(?:[a-z0-9]+\s+){0,2}(password|passphrase|passwd|pwd)\b(?!\s+manager\b)""", RegexOption.IGNORE_CASE),
    )
    private val pinPatterns = listOf(
        Regex("""\b(upi|atm|debit|credit|card|bank|login|app)\s*pin\b""", RegexOption.IGNORE_CASE),
        Regex("""\bmpin\b""", RegexOption.IGNORE_CASE),
        Regex("""\b(cvv|cvc|cid)\b(\s*[:=]?\s*\d{3,4})?""", RegexOption.IGNORE_CASE),
        Regex("""\bpin\s*[:=]\s*\d{4,8}\b""", RegexOption.IGNORE_CASE),
        Regex("""\bpin\s+(is|was)\s+\d{4,8}\b""", RegexOption.IGNORE_CASE),
    )
    private val apiKeyPatterns = listOf(
        Regex("""\bsk-[A-Za-z0-9_-]{16,}\b"""),
        Regex("""\bAIza[A-Za-z0-9_-]{20,}\b"""),
        Regex("""\bgh[pousr]_[A-Za-z0-9]{20,}\b"""),
        Regex("""\bAKIA[0-9A-Z]{16}\b"""),
        Regex("""\bapi[_\s-]?key\s*[:=]\s*\S+""", RegexOption.IGNORE_CASE),
    )
    private val cardGrouped = Regex("""(?<!\d)\d{4}[\s-]\d{4}[\s-]\d{4}[\s-]\d{1,7}(?!\d)""")
    private val cardCandidate = Regex("""(?<!\d)(?:\d[\s-]?){13,19}(?!\d)""")

    private fun passesLuhn(digits: String): Boolean {
        if (digits.length !in 13..19 || digits.any { !it.isDigit() }) return false
        var total = 0
        digits.reversed().forEachIndexed { idx, ch ->
            var n = ch - '0'
            if (idx % 2 == 1) {
                n *= 2
                if (n > 9) n -= 9
            }
            total += n
        }
        return total % 10 == 0
    }

    fun detectSecret(text: String): String? {
        if (text.isEmpty()) return null
        if (otpPatterns.any { it.containsMatchIn(text) }) return "otp"
        if (passwordPatterns.any { it.containsMatchIn(text) }) return "password"
        if (pinPatterns.any { it.containsMatchIn(text) }) return "pin"
        if (apiKeyPatterns.any { it.containsMatchIn(text) }) return "api_key"
        if (cardGrouped.containsMatchIn(text)) return "card_number"
        for (m in cardCandidate.findAll(text)) {
            val digits = m.value.filter { it.isDigit() }
            if (passesLuhn(digits)) return "card_number"
        }
        return null
    }
}
