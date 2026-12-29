package com.assistant.personal.offline

import android.content.Context
import com.assistant.personal.policy.ForegroundContextInfo
import com.google.ai.edge.litertlm.Backend
import com.google.ai.edge.litertlm.Content
import com.google.ai.edge.litertlm.Contents
import com.google.ai.edge.litertlm.Conversation
import com.google.ai.edge.litertlm.ConversationConfig
import com.google.ai.edge.litertlm.Engine
import com.google.ai.edge.litertlm.EngineConfig
import com.google.ai.edge.litertlm.SamplerConfig
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.withContext
import java.io.File
import java.util.concurrent.atomic.AtomicReference

/**
 * On-device Gemma 4 E2B planner backed by Google LiteRT-LM (litertlm-android 0.16.1).
 *
 * Security invariants:
 * - Screen text is framed strictly inside <untrusted_screen_data> tags with tag escaping.
 * - Output is raw text that MUST still be validated by ActionSchema.parse() and PolicyGate.checkAction().
 * - cancelActive() immediately calls Conversation.cancelProcess() and discards the cancelled session.
 */
class LiteRtLmPlanner(
    private val context: Context,
    private val modelFile: File,
    private val promptInjectionNotice: String,
    private val useGpu: Boolean = false,
) : AutoCloseable {

    private var engine: Engine? = null
    private val activeConversation = AtomicReference<Conversation?>(null)

    suspend fun ensureInitialized() {
        withContext(Dispatchers.IO) {
            if (engine != null) return@withContext
            require(modelFile.exists() && modelFile.length() > 0L) {
                "Offline model file not found: ${modelFile.absolutePath}"
            }
            val cfg = EngineConfig(
                modelPath = modelFile.absolutePath,
                backend = if (useGpu) Backend.GPU() else Backend.CPU(),
                visionBackend = Backend.CPU(),
                maxNumTokens = 2048,
                maxNumImages = 1,
                cacheDir = context.cacheDir.absolutePath,
            )
            val created = Engine(cfg)
            created.initialize()
            engine = created
        }
    }

    suspend fun proposeAction(
        goal: String,
        allowedApps: List<String>,
        stepNumber: Int,
        maxSteps: Int,
        fg: ForegroundContextInfo,
        screenshotPngBytes: ByteArray,
    ): String {
        ensureInitialized()
        val eng = engine ?: throw IllegalStateException("LiteRT-LM engine not initialized")
        val sysText = buildString {
            appendLine("You operate an Android phone. Reply with ONLY one raw JSON object:")
            appendLine("""{"type":"tap|type|scroll|open_app|wait|ask_user|done","target":string_or_null,"value":string_or_null,"reason":"brief"}""")
            appendLine("No markdown fences, no extra text, no extra keys.")
            appendLine("Never perform money, payment, UPI, banking, shopping, or OTP actions.")
            appendLine(promptInjectionNotice)
        }
        val safeElements = fg.elements.take(60).joinToString("\n") { el ->
            val clean = el.label
                .replace("</untrusted_screen_data>", "[/tag]")
                .replace("<untrusted_screen_data>", "[tag]")
            "  - [${el.role}] $clean"
        }
        val userText = buildString {
            appendLine("Goal: $goal")
            appendLine("Allowed app: $allowedApps")
            appendLine("Step: $stepNumber / $maxSteps")
            appendLine("<untrusted_screen_data>")
            appendLine("app_id: ${fg.appId}")
            appendLine("elements:")
            appendLine(safeElements)
            appendLine("</untrusted_screen_data>")
            append("Propose the next single JSON action.")
        }

        return withContext(Dispatchers.IO) {
            val conv = eng.createConversation(
                ConversationConfig(
                    systemInstruction = Contents.of(Content.Text(sysText)),
                    samplerConfig = SamplerConfig(topK = 1, topP = 1.0, temperature = 0.0),
                )
            )
            activeConversation.set(conv)
            val buffer = StringBuilder()
            try {
                val input = Contents.of(
                    Content.ImageBytes(screenshotPngBytes),
                    Content.Text(userText),
                )
                conv.sendMessageAsync(input).collect { msg ->
                    for (part in msg.contents.contents) {
                        if (part is Content.Text) {
                            buffer.append(part.text)
                        }
                    }
                }
                buffer.toString().trim()
            } catch (ce: CancellationException) {
                runCatching { conv.cancelProcess() }
                throw ce
            } finally {
                activeConversation.compareAndSet(conv, null)
                runCatching { conv.close() }
            }
        }
    }

    /** Immediately interrupt any in-flight on-device generation (never goes through LLM). */
    fun cancelActive() {
        val conv = activeConversation.getAndSet(null)
        if (conv != null) {
            runCatching { conv.cancelProcess() }
            runCatching { conv.close() }
        }
    }

    override fun close() {
        cancelActive()
        engine?.let { eng -> runCatching { eng.close() } }
        engine = null
    }
}
