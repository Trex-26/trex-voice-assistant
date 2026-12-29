package com.assistant.personal.pairing

import com.assistant.personal.control.TaskStateHolder
import com.assistant.personal.policy.ForegroundContextInfo
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress
import java.util.concurrent.TimeUnit

data class PcPairingConfig(
    val host: String,
    val port: Int = 8765,
    val token: String,
)

/**
 * OkHttp client for the paired PC FastAPI server over Tailscale.
 * Refuses any non-loopback / non-Tailscale host so traffic never goes to arbitrary public servers.
 */
class PcClient(private val config: PcPairingConfig) {
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()
    private val client = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .writeTimeout(15, TimeUnit.SECONDS)
        .build()

    init {
        require(isLoopbackOrTailscaleHost(config.host)) {
            "PC host must be loopback or Tailscale IP (100.64.0.0/10), got '${config.host}'"
        }
        require(config.port in 1..65535) { "Invalid port: ${config.port}" }
        require(config.token.isNotBlank()) { "Pairing token cannot be blank" }
    }

    private fun baseUrl(): String {
        val hostFormatted = if (config.host.contains(":")) "[${config.host}]" else config.host
        return "http://$hostFormatted:${config.port}"
    }

    private fun baseRequest(path: String): Request.Builder =
        Request.Builder()
            .url("${baseUrl()}$path")
            .header("X-Pairing-Token", config.token)

    fun checkHealthAndPolicy(): String {
        val req = baseRequest("/api/v1/policy").get().build()
        client.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) throw IllegalStateException("PC rejected request: HTTP ${resp.code}")
            val body = resp.body?.string() ?: throw IllegalStateException("Empty response")
            return JSONObject(body).getString("sha256")
        }
    }

    fun requestNextAction(
        taskId: String,
        goal: String,
        approvedApps: List<String>,
        approvedDomains: List<String>,
        stepNumber: Int,
        context: ForegroundContextInfo,
        screenshotB64: String,
        recentHistory: List<String>,
    ): JSONObject {
        val elementsArr = JSONArray()
        for (el in context.elements) {
            elementsArr.put(
                JSONObject()
                    .put("label", el.label)
                    .put("role", el.role)
                    .put("is_notification", el.isNotification)
                    .put("is_otp_redacted", el.isOtpRedacted)
            )
        }
        val payload = JSONObject()
            .put("task_id", taskId)
            .put("goal", goal)
            .put("approved_apps", JSONArray(approvedApps))
            .put("approved_domains", JSONArray(approvedDomains))
            .put("step_number", stepNumber)
            .put(
                "foreground_context",
                JSONObject()
                    .put("app_id", context.appId)
                    .put("window_title", context.windowTitle)
                    .put("url", context.url ?: JSONObject.NULL)
                    .put("is_browser", context.isBrowser)
                    .put("elements", elementsArr)
                    .put("has_otp_notification", context.hasOtpNotification)
                    .put("is_otp_surface", context.isOtpSurface)
            )
            .put("screenshot_b64", screenshotB64)
            .put("mime_type", "image/png")
            .put("recent_history", JSONArray(recentHistory.takeLast(5)))

        val req = baseRequest("/api/v1/device/step")
            .post(payload.toString().toRequestBody(jsonMedia))
            .build()

        val call = client.newCall(req)
        TaskStateHolder.setInFlightCall(call)
        try {
            call.execute().use { resp ->
                if (!resp.isSuccessful) throw IllegalStateException("PC planning failed: HTTP ${resp.code}")
                val text = resp.body?.string() ?: throw IllegalStateException("Empty planning response")
                return JSONObject(text)
            }
        } finally {
            TaskStateHolder.clearInFlightCall(call)
        }
    }

    fun syncPull(): JSONObject {
        val req = baseRequest("/api/v1/sync/pull").get().build()
        client.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) throw IllegalStateException("Sync pull failed: HTTP ${resp.code}")
            return JSONObject(resp.body?.string() ?: "{}")
        }
    }

    companion object {
        fun isLoopbackOrTailscaleHost(host: String): Boolean {
            val cleaned = host.trim().lowercase()
            if (cleaned == "localhost" || cleaned == "10.0.2.2") return true // 10.0.2.2 = Android emulator loopback
            val addr = try {
                InetAddress.getByName(cleaned)
            } catch (_: Exception) {
                return false
            }
            if (addr.isLoopbackAddress) return true
            if (addr is Inet4Address) {
                val b = addr.address
                val first = b[0].toInt() and 0xFF
                val second = b[1].toInt() and 0xFF
                // Tailscale CGNAT: 100.64.0.0/10 (second octet 64..127)
                return first == 100 && second in 64..127
            }
            if (addr is Inet6Address) {
                val b = addr.address
                // fd7a:115c:a1e0::/48
                return (b[0].toInt() and 0xFF) == 0xFD &&
                    (b[1].toInt() and 0xFF) == 0x7A &&
                    (b[2].toInt() and 0xFF) == 0x11 &&
                    (b[3].toInt() and 0xFF) == 0x5C &&
                    (b[4].toInt() and 0xFF) == 0xA1 &&
                    (b[5].toInt() and 0xFF) == 0xE0
            }
            return false
        }
    }
}
