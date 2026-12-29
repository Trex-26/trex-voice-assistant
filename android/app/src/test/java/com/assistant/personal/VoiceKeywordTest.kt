package com.assistant.personal

import com.assistant.personal.voice.VoiceControlKeywords
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class VoiceKeywordTest {
    @Test
    fun matchesControlKeywordsIdenticallyToPython() {
        assertEquals("stop", VoiceControlKeywords.match("stop", activeTask = true))
        assertEquals("stop", VoiceControlKeywords.match("please stop now", activeTask = true))
        assertEquals("stop", VoiceControlKeywords.match("emergency stop", activeTask = true))
        assertEquals("stop", VoiceControlKeywords.match("abort task", activeTask = true))
        assertEquals("pause", VoiceControlKeywords.match("hold on for a second", activeTask = true))
        assertEquals("resume", VoiceControlKeywords.match("continue task", activeTask = true))
        assertEquals("discard", VoiceControlKeywords.match("stop and discard task", activeTask = true))
        assertNull(VoiceControlKeywords.match("open notepad and write notes", activeTask = true))

        // Dictation mode (inactive task): embedded word ignored, exact short command matched.
        assertNull(VoiceControlKeywords.match("write stop sign in notes", activeTask = false))
        assertEquals("pause", VoiceControlKeywords.match("pause", activeTask = false))
        assertEquals("stop", VoiceControlKeywords.match("stop now", activeTask = false))
    }
}
