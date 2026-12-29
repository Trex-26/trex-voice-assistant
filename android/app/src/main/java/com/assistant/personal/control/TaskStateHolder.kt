package com.assistant.personal.control

import com.assistant.personal.policy.ActionProposal
import com.assistant.personal.policy.PolicyResult
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import okhttp3.Call
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

enum class AndroidTaskState(val label: String) {
    IDLE("idle"),
    AWAITING_APPROVAL("awaiting_approval"),
    RUNNING("running"),
    PAUSED("paused"),
    AWAITING_CONFIRMATION("awaiting_confirmation"),
    AWAITING_USER_INPUT("awaiting_user_input"),
    DONE("done"),
    STOPPED("stopped"),
    REFUSED("refused"),
    DISCARDED("discarded"),
}

data class PendingConfirmation(
    val action: ActionProposal,
    val verdict: PolicyResult,
)

data class TaskUiSnapshot(
    val taskId: String? = null,
    val goal: String = "",
    val state: AndroidTaskState = AndroidTaskState.IDLE,
    val allowedApps: List<String> = emptyList(),
    val allowedDomains: List<String> = emptyList(),
    val plannedSteps: List<String> = emptyList(),
    val executedSteps: Int = 0,
    val maxSteps: Int = 30,
    val statusNote: String = "",
    val logs: List<String> = emptyList(),
    val pendingConfirmation: PendingConfirmation? = null,
)

/**
 * Single process-wide controller state for Connected (Phase 5) and Offline (Phase 6) modes.
 * Pause/Resume/Stop/Discard commands NEVER go through any LLM.
 */
object TaskStateHolder {
    private val _uiState = MutableStateFlow(TaskUiSnapshot())
    val uiState: StateFlow<TaskUiSnapshot> = _uiState.asStateFlow()

    val generation = AtomicInteger(0)
    @Volatile var needsFreshScreenshot: Boolean = false
    private val inFlightCall = AtomicReference<Call?>(null)
    @Volatile var onCancelActiveWork: (() -> Unit)? = null
    @Volatile var onDiscardStorage: ((String) -> Unit)? = null
    @Volatile var onStateNotificationUpdate: ((TaskUiSnapshot) -> Unit)? = null
    @Volatile var onConfirmationResult: ((Boolean) -> Unit)? = null

    fun setInFlightCall(call: Call?) {
        inFlightCall.set(call)
    }

    fun clearInFlightCall(call: Call?) {
        inFlightCall.compareAndSet(call, null)
    }

    private fun update(transform: (TaskUiSnapshot) -> TaskUiSnapshot) {
        val next = transform(_uiState.value)
        _uiState.value = next
        onStateNotificationUpdate?.invoke(next)
    }

    fun appendLog(line: String) {
        update { it.copy(logs = (it.logs + line).takeLast(120)) }
    }

    fun setProposal(
        taskId: String,
        goal: String,
        allowedApps: List<String>,
        allowedDomains: List<String>,
        plannedSteps: List<String>,
    ) {
        generation.incrementAndGet()
        update {
            TaskUiSnapshot(
                taskId = taskId,
                goal = goal,
                state = AndroidTaskState.AWAITING_APPROVAL,
                allowedApps = allowedApps,
                allowedDomains = allowedDomains,
                plannedSteps = plannedSteps,
                statusNote = "Waiting for your approval",
                logs = it.logs + "[proposal] $goal (apps=$allowedApps)",
            )
        }
    }

    fun refuse(goal: String, reason: String) {
        generation.incrementAndGet()
        update {
            it.copy(
                goal = goal,
                state = AndroidTaskState.REFUSED,
                statusNote = reason,
                pendingConfirmation = null,
                logs = it.logs + "[policy] REFUSED: $reason",
            )
        }
    }

    fun markApprovedRunning() {
        generation.incrementAndGet()
        needsFreshScreenshot = true
        update {
            it.copy(
                state = AndroidTaskState.RUNNING,
                statusNote = "Running (policy gate active)",
                pendingConfirmation = null,
                logs = it.logs + "[user] Approved task start",
            )
        }
    }

    fun incrementStep(note: String) {
        update {
            it.copy(
                executedSteps = it.executedSteps + 1,
                statusNote = note,
                logs = it.logs + "[step ${it.executedSteps + 1}] $note",
            )
        }
    }

    fun requestConfirmation(action: ActionProposal, verdict: PolicyResult, callback: (Boolean) -> Unit) {
        onConfirmationResult = callback
        update {
            it.copy(
                state = AndroidTaskState.AWAITING_CONFIRMATION,
                pendingConfirmation = PendingConfirmation(action, verdict),
                statusNote = "Confirmation required: ${verdict.rule}",
                logs = it.logs + "[policy] Confirm ${verdict.rule}: ${action.type} '${action.target}'",
            )
        }
    }

    fun resolveConfirmation(approved: Boolean) {
        val cb = onConfirmationResult
        onConfirmationResult = null
        update {
            it.copy(
                state = if (approved) AndroidTaskState.RUNNING else AndroidTaskState.STOPPED,
                pendingConfirmation = null,
                statusNote = if (approved) "Confirmed; continuing" else "Declined by user",
                logs = it.logs + "[user] Confirmation=${if (approved) "YES" else "NO"}",
            )
        }
        cb?.invoke(approved)
    }

    fun finish(state: AndroidTaskState, reason: String) {
        generation.incrementAndGet()
        inFlightCall.getAndSet(null)?.cancel()
        onConfirmationResult = null
        update {
            it.copy(
                state = state,
                statusNote = reason,
                pendingConfirmation = null,
                logs = it.logs + "[${state.label}] $reason",
            )
        }
    }

    /** Direct Pause — cancels in-flight HTTP call and invalidates stale results. */
    fun pause() {
        val cur = _uiState.value
        if (cur.state != AndroidTaskState.RUNNING) return
        generation.incrementAndGet()
        inFlightCall.getAndSet(null)?.cancel()
        onCancelActiveWork?.invoke()
        update {
            it.copy(
                state = AndroidTaskState.PAUSED,
                statusNote = "Paused (stale action dropped)",
                logs = it.logs + "[control] Paused by user",
            )
        }
    }

    /** Direct Resume — requires a fresh foreground check + fresh screenshot first. */
    fun resume() {
        val cur = _uiState.value
        if (cur.state != AndroidTaskState.PAUSED) return
        generation.incrementAndGet()
        needsFreshScreenshot = true
        update {
            it.copy(
                state = AndroidTaskState.RUNNING,
                statusNote = "Resumed (fresh screenshot required)",
                logs = it.logs + "[control] Resumed by user",
            )
        }
    }

    /** Direct Stop — cancels immediately, keeps logs. */
    fun stop(reason: String = "Stopped by user") {
        generation.incrementAndGet()
        inFlightCall.getAndSet(null)?.cancel()
        onCancelActiveWork?.invoke()
        onConfirmationResult = null
        update {
            it.copy(
                state = AndroidTaskState.STOPPED,
                statusNote = reason,
                pendingConfirmation = null,
                logs = it.logs + "[control] $reason",
            )
        }
    }

    /** Direct Discard — cancels immediately and wipes task plan/steps/messages. */
    fun discard() {
        val tid = _uiState.value.taskId
        generation.incrementAndGet()
        inFlightCall.getAndSet(null)?.cancel()
        onCancelActiveWork?.invoke()
        onConfirmationResult = null
        if (tid != null) {
            onDiscardStorage?.invoke(tid)
        }
        update {
            TaskUiSnapshot(
                state = AndroidTaskState.DISCARDED,
                statusNote = "Discarded (plan, steps, and messages deleted)",
                logs = listOf("[control] Task discarded and wiped."),
            )
        }
    }
}
