package com.assistant.personal.voice

/**
 * Deterministic voice control keyword matcher matching Python assistant_desktop/voice.py.
 * Keywords ALWAYS bypass the LLM.
 */
object VoiceControlKeywords {
    private val discardPatterns = listOf(
        Regex("""\bdiscard(\s+task)?\b""", RegexOption.IGNORE_CASE),
        Regex("""\bdelete\s+task\b""", RegexOption.IGNORE_CASE),
        Regex("""\bscrap\s+task\b""", RegexOption.IGNORE_CASE),
    )
    private val stopPatterns = listOf(
        Regex("""\bemergency\s+stop\b""", RegexOption.IGNORE_CASE),
        Regex("""\bstop(\s+(now|assistant|task))?\b""", RegexOption.IGNORE_CASE),
        Regex("""\babort(\s+task)?\b""", RegexOption.IGNORE_CASE),
        Regex("""\bhalt\b""", RegexOption.IGNORE_CASE),
        Regex("""\bcancel\s+task\b""", RegexOption.IGNORE_CASE),
    )
    private val pausePatterns = listOf(
        Regex("""\bpause(\s+(now|assistant|task))?\b""", RegexOption.IGNORE_CASE),
        Regex("""\bhold\s+on\b""", RegexOption.IGNORE_CASE),
    )
    private val resumePatterns = listOf(
        Regex("""\bresume(\s+(now|assistant|task))?\b""", RegexOption.IGNORE_CASE),
        Regex("""\bcontinue(\s+task)?\b""", RegexOption.IGNORE_CASE),
    )

    private val exactCommands: List<Pair<String, Set<String>>> = listOf(
        "discard" to setOf("discard", "discard task", "delete task", "scrap task"),
        "stop" to setOf("stop", "stop now", "stop task", "stop assistant", "emergency stop", "abort", "abort task", "halt", "cancel task"),
        "pause" to setOf("pause", "pause now", "pause task", "pause assistant", "hold on"),
        "resume" to setOf("resume", "resume now", "resume task", "resume assistant", "continue", "continue task"),
    )

    fun match(text: String, activeTask: Boolean = true): String? {
        val cleaned = text.trim().lowercase().replace(Regex("""\s+"""), " ")
        if (cleaned.isEmpty()) return null
        if (!activeTask) {
            for ((cmd, phrases) in exactCommands) {
                if (cleaned in phrases) return cmd
            }
            return null
        }
        if (discardPatterns.any { it.containsMatchIn(cleaned) }) return "discard"
        if (stopPatterns.any { it.containsMatchIn(cleaned) }) return "stop"
        if (pausePatterns.any { it.containsMatchIn(cleaned) }) return "pause"
        if (resumePatterns.any { it.containsMatchIn(cleaned) }) return "resume"
        return null
    }
}
