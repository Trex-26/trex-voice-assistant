package com.assistant.personal.service

import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Base64
import com.assistant.personal.accessibility.AssistantAccessibilityService
import com.assistant.personal.control.AndroidTaskState
import com.assistant.personal.control.ControlNotificationManager
import com.assistant.personal.control.TaskStateHolder
import com.assistant.personal.offline.LiteRtLmPlanner
import com.assistant.personal.offline.SimpleTaskGuard
import com.assistant.personal.pairing.PcClient
import com.assistant.personal.pairing.PcPairingConfig
import com.assistant.personal.policy.ActionSchema
import com.assistant.personal.policy.PolicyConfig
import com.assistant.personal.policy.PolicyDecision
import com.assistant.personal.policy.PolicyGate
import com.assistant.personal.storage.AppDatabase
import com.assistant.personal.storage.KeystoreSecretBox
import com.assistant.personal.storage.MessageEntity
import com.assistant.personal.storage.StepEntity
import com.assistant.personal.storage.TaskEntity
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import org.json.JSONArray
import java.io.File
import java.time.Instant
import kotlin.coroutines.resume

/**
 * Foreground service executing approved tasks in either:
 * - Connected mode (PC plans via Tailscale FastAPI pairing server)
 * - Offline mode (Gemma 4 E2B locally via LiteRT-LM, simple single-app tasks only)
 *
 * In BOTH modes, the phone enforces PolicyGate.checkForeground() BEFORE every screenshot
 * and PolicyGate.checkAction() BEFORE every executed action.
 */
class AssistantForegroundService : Service() {

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var loopJob: Job? = null
    private var offlinePlanner: LiteRtLmPlanner? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val snap = TaskStateHolder.uiState.value
        val notif = ControlNotificationManager.buildNotification(this, snap)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                ControlNotificationManager.NOTIFICATION_ID,
                notif,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
            )
        } else {
            startForeground(ControlNotificationManager.NOTIFICATION_ID, notif)
        }

        if (intent == null) return START_NOT_STICKY

        val mode = intent.getStringExtra(EXTRA_MODE) ?: MODE_CONNECTED
        val taskId = intent.getStringExtra(EXTRA_TASK_ID) ?: return START_NOT_STICKY
        val goal = intent.getStringExtra(EXTRA_GOAL) ?: return START_NOT_STICKY
        val allowedApps = intent.getStringArrayListExtra(EXTRA_ALLOWED_APPS)?.toList() ?: emptyList()
        val allowedDomains = intent.getStringArrayListExtra(EXTRA_ALLOWED_DOMAINS)?.toList() ?: emptyList()
        val pcHost = intent.getStringExtra(EXTRA_PC_HOST) ?: "127.0.0.1"
        val pcPort = intent.getIntExtra(EXTRA_PC_PORT, 8765)
        val modelPath = intent.getStringExtra(EXTRA_MODEL_PATH)

        TaskStateHolder.onCancelActiveWork = {
            offlinePlanner?.cancelActive()
            loopJob?.cancel()
        }

        loopJob?.cancel()
        loopJob = serviceScope.launch {
            try {
                runTaskLoop(mode, taskId, goal, allowedApps, allowedDomains, pcHost, pcPort, modelPath)
            } finally {
                stopForeground(STOP_FOREGROUND_DETACH)
                stopSelf(startId)
            }
        }
        return START_NOT_STICKY
    }

    private suspend fun runTaskLoop(
        mode: String,
        taskId: String,
        goal: String,
        allowedApps: List<String>,
        allowedDomains: List<String>,
        pcHost: String,
        pcPort: Int,
        modelPath: String?,
    ) {
        val db = AppDatabase.getInstance(applicationContext)
        val policyCfg = assets.open("policy.json").bufferedReader().use {
            PolicyConfig.fromJson(it.readText())
        }
        val policy = PolicyGate(policyCfg, allowedApps, allowedDomains)
        val maxSteps = if (mode == MODE_OFFLINE) SimpleTaskGuard.OFFLINE_MAX_STEPS else policyCfg.maxSteps

        // 1. Intake / Offline eligibility check
        val intake = if (mode == MODE_OFFLINE) {
            SimpleTaskGuard.checkOfflineEligibility(goal, policy, allowedApps)
        } else {
            policy.checkIntake(goal)
        }
        if (intake.decision != PolicyDecision.ALLOW) {
            TaskStateHolder.refuse(goal, intake.reason)
            return
        }

        val accService = AssistantAccessibilityService.instance
        if (accService == null) {
            TaskStateHolder.finish(AndroidTaskState.STOPPED, "Accessibility Executor is not enabled.")
            return
        }

        val now = Instant.now().toString()
        withContext(Dispatchers.IO) {
            db.taskDao().upsertTask(
                TaskEntity(
                    taskId = taskId,
                    goal = goal,
                    state = AndroidTaskState.RUNNING.label,
                    planJson = null,
                    approvedAppsJson = JSONArray(allowedApps).toString(),
                    approvedDomainsJson = JSONArray(allowedDomains).toString(),
                    createdAt = now,
                    updatedAt = now,
                )
            )
            db.taskDao().insertMessage(
                MessageEntity(taskId = taskId, role = "user", content = goal, timestamp = now)
            )
        }

        val pcClient = if (mode == MODE_CONNECTED) {
            val token = KeystoreSecretBox.loadPairingToken(applicationContext)
            if (token.isNullOrBlank()) {
                TaskStateHolder.finish(AndroidTaskState.STOPPED, "No PC pairing token saved.")
                return
            }
            try {
                PcClient(PcPairingConfig(pcHost, pcPort, token))
            } catch (e: Exception) {
                TaskStateHolder.finish(AndroidTaskState.STOPPED, e.message ?: "Invalid PC host")
                return
            }
        } else {
            null
        }

        if (mode == MODE_OFFLINE) {
            if (modelPath.isNullOrBlank()) {
                TaskStateHolder.finish(AndroidTaskState.STOPPED, "No .litertlm model imported for offline mode.")
                return
            }
            offlinePlanner = LiteRtLmPlanner(
                context = applicationContext,
                modelFile = File(modelPath),
                promptInjectionNotice = policyCfg.promptInjectionNotice,
                useGpu = false,
            )
        }

        var step = 0
        val historyLines = mutableListOf<String>()
        val allowedAppSet = allowedApps.map { it.lowercase() }.toSet()
        val allowedDomainSet = allowedDomains.map { it.lowercase() }.toSet()

        try {
            while (step < maxSteps) {
                val snap = TaskStateHolder.uiState.value
                when (snap.state) {
                    AndroidTaskState.PAUSED -> {
                        delay(200)
                        continue
                    }
                    AndroidTaskState.RUNNING -> Unit
                    else -> break
                }

                val gen = TaskStateHolder.generation.get()

                // 2. Inspect foreground + policy check BEFORE taking any screenshot
                val fg = accService.inspectForeground(policy)
                val (fgVerdict, shotB64) = accService.captureScreenshotIfAllowed(
                    policy, fg, allowedAppSet, allowedDomainSet
                )
                if (fgVerdict.decision != PolicyDecision.ALLOW || shotB64 == null) {
                    recordStep(db, taskId, step + 1, null, fgVerdict.rule, false, "Blocked before screenshot")
                    val endState = if (fgVerdict.decision == PolicyDecision.ASK_USER) {
                        AndroidTaskState.AWAITING_USER_INPUT
                    } else {
                        AndroidTaskState.STOPPED
                    }
                    TaskStateHolder.finish(endState, fgVerdict.reason)
                    break
                }
                TaskStateHolder.needsFreshScreenshot = false

                // 3. Call planner (Connected PC or Offline LiteRT-LM)
                val rawActionJson = try {
                    if (mode == MODE_OFFLINE) {
                        val pngBytes = Base64.decode(shotB64, Base64.NO_WRAP)
                        offlinePlanner!!.proposeAction(goal, allowedApps, step + 1, maxSteps, fg, pngBytes)
                    } else {
                        val resp = withContext(Dispatchers.IO) {
                            pcClient!!.requestNextAction(
                                taskId, goal, allowedApps, allowedDomains, step + 1, fg, shotB64, historyLines
                            )
                        }
                        if (!resp.optBoolean("allowed", false)) {
                            val pr = resp.optJSONObject("policy_result")
                            val reason = pr?.optString("reason") ?: resp.optString("note", "Blocked by PC policy")
                            TaskStateHolder.finish(AndroidTaskState.STOPPED, reason)
                            break
                        }
                        val actObj = resp.optJSONObject("action")
                            ?: run {
                                TaskStateHolder.finish(AndroidTaskState.STOPPED, "PC returned no action.")
                                break
                            }
                        actObj.toString()
                    }
                } catch (_: CancellationException) {
                    if (TaskStateHolder.uiState.value.state == AndroidTaskState.PAUSED) {
                        TaskStateHolder.appendLog("[control] Dropped cancelled in-flight action on pause.")
                        continue
                    }
                    break
                } catch (e: Exception) {
                    TaskStateHolder.finish(AndroidTaskState.STOPPED, "Planner error: ${e.message}")
                    break
                }

                // Generation guard drops any stale action that raced with Pause/Stop/Discard.
                if (gen != TaskStateHolder.generation.get() ||
                    TaskStateHolder.uiState.value.state != AndroidTaskState.RUNNING
                ) {
                    TaskStateHolder.appendLog("[control] Dropped stale planner action.")
                    continue
                }

                // 4. Independent on-phone schema + policy check before execution
                val proposal = try {
                    ActionSchema.parse(rawActionJson)
                } catch (e: Exception) {
                    recordStep(db, taskId, step + 1, rawActionJson, "invalid_action_schema", false, "Invalid JSON")
                    TaskStateHolder.finish(AndroidTaskState.STOPPED, e.message ?: "Invalid action JSON")
                    break
                }
                val actionVerdict = policy.checkAction(proposal, fg, allowedAppSet, allowedDomainSet)
                if (actionVerdict.decision == PolicyDecision.DENY) {
                    recordStep(db, taskId, step + 1, rawActionJson, actionVerdict.rule, false, "Hard-blocked on device")
                    TaskStateHolder.finish(AndroidTaskState.STOPPED, actionVerdict.reason)
                    break
                }
                if (actionVerdict.decision == PolicyDecision.ASK_USER) {
                    recordStep(db, taskId, step + 1, rawActionJson, actionVerdict.rule, false, "Outside allowlist")
                    TaskStateHolder.finish(AndroidTaskState.AWAITING_USER_INPUT, actionVerdict.reason)
                    break
                }

                var confirmedSensitive = false
                if (actionVerdict.decision == PolicyDecision.REQUIRE_CONFIRMATION) {
                    confirmedSensitive = suspendCancellableCoroutine { cont ->
                        TaskStateHolder.requestConfirmation(proposal, actionVerdict) { allowed ->
                            if (cont.isActive) cont.resume(allowed)
                        }
                    }
                    if (!confirmedSensitive) {
                        recordStep(db, taskId, step + 1, rawActionJson, actionVerdict.rule, false, "Declined by user")
                        break
                    }
                }

                if (proposal.type == "done") {
                    recordStep(db, taskId, step + 1, rawActionJson, null, false, "Done")
                    TaskStateHolder.finish(AndroidTaskState.DONE, proposal.reason)
                    break
                }
                if (proposal.type == "ask_user") {
                    recordStep(db, taskId, step + 1, rawActionJson, null, false, "Asked user")
                    TaskStateHolder.finish(AndroidTaskState.AWAITING_USER_INPUT, proposal.value ?: proposal.reason)
                    break
                }

                if (gen != TaskStateHolder.generation.get() && !confirmedSensitive) {
                    continue
                }
                if (TaskStateHolder.uiState.value.state != AndroidTaskState.RUNNING) {
                    continue
                }

                val (_, execNote) = accService.validateAndExecute(
                    rawActionJson, policy, allowedAppSet, allowedDomainSet, confirmedSensitive
                )
                step++
                historyLines.add("step $step: ${proposal.type} '${proposal.target}' -> $execNote")
                recordStep(db, taskId, step, rawActionJson, actionVerdict.rule, true, execNote)
                TaskStateHolder.incrementStep(execNote)
                delay(350)
            }
            if (step >= maxSteps && TaskStateHolder.uiState.value.state == AndroidTaskState.RUNNING) {
                TaskStateHolder.finish(AndroidTaskState.STOPPED, "Reached max step limit ($maxSteps).")
            }
        } finally {
            offlinePlanner?.close()
            offlinePlanner = null
            TaskStateHolder.onCancelActiveWork = null
        }
    }

    private suspend fun recordStep(
        db: AppDatabase,
        taskId: String,
        stepNumber: Int,
        actionJson: String?,
        rule: String?,
        executed: Boolean,
        note: String,
    ) {
        if (TaskStateHolder.uiState.value.state == AndroidTaskState.DISCARDED) return
        withContext(Dispatchers.IO) {
            db.taskDao().insertStep(
                StepEntity(
                    taskId = taskId,
                    stepNumber = stepNumber,
                    actionJson = actionJson,
                    policyRule = rule,
                    executed = executed,
                    note = note,
                    timestamp = Instant.now().toString(),
                )
            )
        }
    }

    override fun onDestroy() {
        offlinePlanner?.close()
        serviceScope.cancel()
        super.onDestroy()
    }

    companion object {
        const val MODE_CONNECTED = "connected"
        const val MODE_OFFLINE = "offline"

        const val EXTRA_MODE = "mode"
        const val EXTRA_TASK_ID = "task_id"
        const val EXTRA_GOAL = "goal"
        const val EXTRA_ALLOWED_APPS = "allowed_apps"
        const val EXTRA_ALLOWED_DOMAINS = "allowed_domains"
        const val EXTRA_PC_HOST = "pc_host"
        const val EXTRA_PC_PORT = "pc_port"
        const val EXTRA_MODEL_PATH = "model_path"

        fun start(
            context: Context,
            mode: String,
            taskId: String,
            goal: String,
            allowedApps: List<String>,
            allowedDomains: List<String>,
            pcHost: String,
            pcPort: Int,
            modelPath: String?,
        ) {
            val intent = Intent(context, AssistantForegroundService::class.java).apply {
                putExtra(EXTRA_MODE, mode)
                putExtra(EXTRA_TASK_ID, taskId)
                putExtra(EXTRA_GOAL, goal)
                putStringArrayListExtra(EXTRA_ALLOWED_APPS, ArrayList(allowedApps))
                putStringArrayListExtra(EXTRA_ALLOWED_DOMAINS, ArrayList(allowedDomains))
                putExtra(EXTRA_PC_HOST, pcHost)
                putExtra(EXTRA_PC_PORT, pcPort)
                if (modelPath != null) putExtra(EXTRA_MODEL_PATH, modelPath)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }
    }
}
