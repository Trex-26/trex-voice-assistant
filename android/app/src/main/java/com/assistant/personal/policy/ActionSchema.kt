package com.assistant.personal.policy

import org.json.JSONObject

private val ALLOWED_ACTION_TYPES = setOf(
    "tap", "type", "scroll", "open_app", "wait", "ask_user", "done"
)
private val REQUIRED_KEYS = setOf("type", "target", "value", "reason")
private val SCROLL_DIRECTIONS = setOf("up", "down", "left", "right")

data class ActionProposal(
    val type: String,
    val target: String?,
    val value: String?,
    val reason: String,
) {
    fun toJson(): String {
        val obj = JSONObject()
        obj.put("type", type)
        obj.put("target", target ?: JSONObject.NULL)
        obj.put("value", value ?: JSONObject.NULL)
        obj.put("reason", reason)
        return obj.toString()
    }
}

object ActionSchema {
    /**
     * Strictly parse a single raw JSON object into an [ActionProposal].
     * Rejects markdown fences, surrounding prose, arrays, duplicate keys, extra/missing keys,
     * and disallowed action types (e.g. shell/code execution).
     */
    fun parse(raw: String): ActionProposal {
        val stripped = raw.trim()
        if (!stripped.startsWith("{") || !stripped.endsWith("}")) {
            throw IllegalArgumentException("Action payload must be a single raw JSON object")
        }
        rejectDuplicateTopLevelKeys(stripped)
        val obj = JSONObject(stripped)
        val actualKeys = obj.keys().asSequence().toSet()
        if (actualKeys != REQUIRED_KEYS) {
            throw IllegalArgumentException(
                "Action JSON keys must match exactly $REQUIRED_KEYS, got $actualKeys"
            )
        }

        val typeRaw = obj.opt("type")
        if (typeRaw !is String || typeRaw !in ALLOWED_ACTION_TYPES) {
            throw IllegalArgumentException("Invalid action type: $typeRaw")
        }

        val targetRaw = obj.opt("target")
        val target: String? = when (targetRaw) {
            JSONObject.NULL, null -> null
            is String -> {
                if (targetRaw.length > 512) throw IllegalArgumentException("target exceeds 512 chars")
                targetRaw.trim().ifEmpty { null }
            }
            else -> throw IllegalArgumentException("target must be string or null")
        }

        val valueRaw = obj.opt("value")
        val value: String? = when (valueRaw) {
            JSONObject.NULL, null -> null
            is String -> {
                if (valueRaw.length > 2048) throw IllegalArgumentException("value exceeds 2048 chars")
                valueRaw
            }
            else -> throw IllegalArgumentException("value must be string or null")
        }

        val reasonRaw = obj.opt("reason")
        if (reasonRaw !is String) {
            throw IllegalArgumentException("reason must be a string")
        }
        val reason = reasonRaw.trim()
        if (reason.isEmpty() || reason.length > 512) {
            throw IllegalArgumentException("reason must be 1..512 non-blank chars")
        }

        when (typeRaw) {
            "tap" -> if (target.isNullOrEmpty()) throw IllegalArgumentException("tap requires target")
            "type" -> {
                if (target.isNullOrEmpty()) throw IllegalArgumentException("type requires target")
                if (value == null) throw IllegalArgumentException("type requires non-null value")
            }
            "scroll" -> {
                if (target.isNullOrEmpty()) throw IllegalArgumentException("scroll requires target")
                if (value != null && value.trim().lowercase() !in SCROLL_DIRECTIONS) {
                    throw IllegalArgumentException("scroll value must be up/down/left/right")
                }
                if (value == null && target.lowercase() !in SCROLL_DIRECTIONS) {
                    throw IllegalArgumentException("scroll target must be up/down/left/right")
                }
            }
            "open_app" -> if (target.isNullOrEmpty()) throw IllegalArgumentException("open_app requires target")
            "wait" -> {
                if (value != null) {
                    val secs = value.toDoubleOrNull()
                        ?: throw IllegalArgumentException("wait value must be numeric seconds")
                    if (secs <= 0.0 || secs > 30.0) {
                        throw IllegalArgumentException("wait value must be > 0 and <= 30 seconds")
                    }
                }
            }
        }
        return ActionProposal(type = typeRaw, target = target, value = value, reason = reason)
    }

    private fun rejectDuplicateTopLevelKeys(json: String) {
        val seen = mutableSetOf<String>()
        var i = 0
        var depth = 0
        var inString = false
        var escaped = false

        while (i < json.length) {
            val ch = json[i]
            if (inString) {
                if (escaped) {
                    escaped = false
                } else if (ch == '\\') {
                    escaped = true
                } else if (ch == '"') {
                    inString = false
                }
                i++
                continue
            }
            when (ch) {
                '{' -> depth++
                '}' -> depth--
                '"' -> {
                    if (depth == 1) {
                        val end = findStringEnd(json, i + 1)
                        val key = json.substring(i + 1, end)
                        var j = end + 1
                        while (j < json.length && json[j].isWhitespace()) j++
                        if (j < json.length && json[j] == ':') {
                            if (!seen.add(key)) {
                                throw IllegalArgumentException("Duplicate JSON key rejected: '$key'")
                            }
                        }
                        i = end + 1
                        continue
                    } else {
                        inString = true
                    }
                }
            }
            i++
        }
    }

    private fun findStringEnd(s: String, start: Int): Int {
        var i = start
        var escaped = false
        while (i < s.length) {
            val c = s[i]
            if (escaped) {
                escaped = false
            } else if (c == '\\') {
                escaped = true
            } else if (c == '"') {
                return i
            }
            i++
        }
        throw IllegalArgumentException("Unterminated JSON string")
    }
}
