package com.assistant.personal.voice

import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.os.SystemClock

/**
 * On-device SpeechRecognizer wrapper (minSdk 30).
 * - Uses createOnDeviceSpeechRecognizer on API 31+ when available.
 * - Falls back to createSpeechRecognizer + EXTRA_PREFER_OFFLINE=true on API 30.
 * - Checks partial transcripts immediately for Pause/Resume/Stop/Discard keywords.
 */
class OfflineVoiceController(
    private val context: Context,
    private val onKeyword: (String) -> Unit,
    private val onDictation: (String) -> Unit,
    private val onStatus: (String) -> Unit,
) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private var recognizer: SpeechRecognizer? = null
    private var continuousGuard = false
    private var activeTaskProvider: () -> Boolean = { false }
    private var lastKeyword = ""
    private var lastKeywordTimeMs = 0L

    private val intent: Intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
        putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
        putExtra(RecognizerIntent.EXTRA_LANGUAGE, "en-US")
        putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
        putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true)
    }

    private fun ensureRecognizer(): SpeechRecognizer {
        recognizer?.let { return it }
        val sr = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
            SpeechRecognizer.isOnDeviceRecognitionAvailable(context)
        ) {
            SpeechRecognizer.createOnDeviceSpeechRecognizer(context)
        } else {
            SpeechRecognizer.createSpeechRecognizer(context)
        }
        sr.setRecognitionListener(object : RecognitionListener {
            override fun onReadyForSpeech(params: Bundle?) {
                onStatus("Voice: listening offline...")
            }

            override fun onBeginningOfSpeech() {}
            override fun onRmsChanged(rmsdB: Float) {}
            override fun onBufferReceived(buffer: ByteArray?) {}
            override fun onEndOfSpeech() {}
            override fun onEvent(eventType: Int, params: Bundle?) {}

            override fun onError(error: Int) {
                val hint = when (error) {
                    SpeechRecognizer.ERROR_NO_MATCH -> "No speech match (ensure offline speech pack is installed)"
                    SpeechRecognizer.ERROR_LANGUAGE_UNAVAILABLE -> "Offline speech pack unavailable"
                    SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS -> "Microphone permission required"
                    else -> "Voice error code=$error"
                }
                onStatus("Voice: $hint")
                if (continuousGuard && error != SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS) {
                    mainHandler.postDelayed({ if (continuousGuard) startInternal() }, 800L)
                }
            }

            override fun onPartialResults(partialResults: Bundle?) {
                val text = partialResults
                    ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                    ?.firstOrNull()
                    ?.trim()
                    .orEmpty()
                if (text.isNotEmpty() && activeTaskProvider()) {
                    maybeEmitKeyword(text, activeTask = true)
                }
            }

            override fun onResults(results: Bundle?) {
                val text = results
                    ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                    ?.firstOrNull()
                    ?.trim()
                    .orEmpty()
                if (text.isNotEmpty()) {
                    val active = activeTaskProvider()
                    val matched = maybeEmitKeyword(text, activeTask = active)
                    if (!matched && !continuousGuard) {
                        onDictation(text)
                    }
                }
                if (continuousGuard) {
                    mainHandler.postDelayed({ if (continuousGuard) startInternal() }, 350L)
                } else {
                    onStatus("Voice: idle")
                }
            }
        })
        recognizer = sr
        return sr
    }

    private fun maybeEmitKeyword(text: String, activeTask: Boolean): Boolean {
        val cmd = VoiceControlKeywords.match(text, activeTask) ?: return false
        val now = SystemClock.elapsedRealtime()
        if (cmd == lastKeyword && (now - lastKeywordTimeMs) < 1000L) return true
        lastKeyword = cmd
        lastKeywordTimeMs = now
        onKeyword(cmd)
        return true
    }

    private fun startInternal() {
        mainHandler.post {
            try {
                ensureRecognizer().startListening(intent)
            } catch (e: Exception) {
                onStatus("Voice unavailable: ${e.message}")
            }
        }
    }

    fun startDictationOnce(activeTaskCheck: () -> Boolean) {
        continuousGuard = false
        activeTaskProvider = activeTaskCheck
        startInternal()
    }

    fun startKeywordGuard(activeTaskCheck: () -> Boolean) {
        continuousGuard = true
        activeTaskProvider = activeTaskCheck
        startInternal()
    }

    fun stop() {
        continuousGuard = false
        mainHandler.post {
            runCatching { recognizer?.stopListening() }
            onStatus("Voice: off")
        }
    }

    fun destroy() {
        continuousGuard = false
        mainHandler.post {
            runCatching { recognizer?.destroy() }
            recognizer = null
        }
    }
}
