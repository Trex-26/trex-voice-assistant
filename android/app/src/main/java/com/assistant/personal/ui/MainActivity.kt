package com.assistant.personal.ui

import android.Manifest
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.Checkbox
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.PrimaryTabRow
import androidx.compose.material3.Surface
import androidx.compose.material3.Tab
import androidx.compose.material3.Text
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import com.assistant.personal.accessibility.AssistantAccessibilityService
import com.assistant.personal.control.AndroidTaskState
import com.assistant.personal.control.ControlNotificationManager
import com.assistant.personal.control.TaskStateHolder
import com.assistant.personal.offline.LocalModelBundle
import com.assistant.personal.offline.ModelBundleManager
import com.assistant.personal.offline.SimpleTaskGuard
import com.assistant.personal.pairing.PcClient
import com.assistant.personal.pairing.PcPairingConfig
import com.assistant.personal.policy.PolicyConfig
import com.assistant.personal.policy.PolicyDecision
import com.assistant.personal.policy.PolicyGate
import com.assistant.personal.service.AssistantForegroundService
import com.assistant.personal.storage.AppDatabase
import com.assistant.personal.storage.KeystoreSecretBox
import com.assistant.personal.storage.MemoryEntity
import com.assistant.personal.storage.MemoryGuard
import com.assistant.personal.storage.RoutineEntity
import com.assistant.personal.voice.OfflineVoiceController
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.UUID

class MainActivity : ComponentActivity() {
    private val notifPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) {}

    var onAudioPermissionGranted: (() -> Unit)? = null
    val audioPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) onAudioPermissionGranted?.invoke()
    }

    var onModelUriPicked: ((android.net.Uri) -> Unit)? = null
    val modelPickerLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocument()
    ) { uri ->
        if (uri != null) onModelUriPicked?.invoke(uri)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            notifPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
        ControlNotificationManager.ensureChannel(this)
        TaskStateHolder.onStateNotificationUpdate = { snap ->
            ControlNotificationManager.showOrUpdate(this, snap)
        }

        val db = AppDatabase.getInstance(this)
        TaskStateHolder.onDiscardStorage = { taskId ->
            kotlinx.coroutines.CoroutineScope(Dispatchers.IO).launch {
                db.taskDao().deleteTaskById(taskId)
            }
        }

        val policyConfig = assets.open("policy.json").bufferedReader().use {
            PolicyConfig.fromJson(it.readText())
        }

        setContent {
            MaterialTheme(colorScheme = darkColorScheme()) {
                Surface(modifier = Modifier.fillMaxSize()) {
                    AssistantScreen(
                        activity = this,
                        db = db,
                        basePolicyConfig = policyConfig,
                    )
                }
            }
        }
    }
}

@Composable
private fun AssistantScreen(
    activity: MainActivity,
    db: AppDatabase,
    basePolicyConfig: PolicyConfig,
) {
    val ui by TaskStateHolder.uiState.collectAsState()
    val scope = rememberCoroutineScope()
    var tabIndex by remember { mutableIntStateOf(0) }

    var goalText by remember { mutableStateOf("") }
    var voiceStatus by remember { mutableStateOf("Voice: off (keywords: stop, pause, resume, discard)") }
    var voiceGuardOn by remember { mutableStateOf(false) }
    val voiceController = remember {
        OfflineVoiceController(
            context = activity,
            onKeyword = { cmd ->
                TaskStateHolder.appendLog("[voice] Keyword '$cmd' (bypassing LLM)")
                when (cmd) {
                    "pause" -> TaskStateHolder.pause()
                    "resume" -> TaskStateHolder.resume()
                    "stop" -> TaskStateHolder.stop("Stopped via voice keyword")
                    "discard" -> TaskStateHolder.discard()
                }
            },
            onDictation = { text ->
                goalText = if (goalText.isBlank()) text else "$goalText $text"
                TaskStateHolder.appendLog("[voice] Dictated: $text")
            },
            onStatus = { voiceStatus = it },
        )
    }
    DisposableEffect(voiceController) {
        onDispose { voiceController.destroy() }
    }
    var executionMode by remember { mutableStateOf(AssistantForegroundService.MODE_CONNECTED) }
    var offlineBundles by remember { mutableStateOf<List<LocalModelBundle>>(ModelBundleManager.listBundles(activity)) }
    var importStatus by remember { mutableStateOf("") }
    val ramGb = remember { ModelBundleManager.totalDeviceRamGb(activity) }
    val fitsE2b = remember { ModelBundleManager.fitsE2bOnDevice(activity) }

    var pcHost by remember { mutableStateOf("100.64.0.10") }
    var pcPort by remember { mutableStateOf("8765") }
    var pcToken by remember { mutableStateOf(KeystoreSecretBox.loadPairingToken(activity).orEmpty()) }
    var pairingStatus by remember { mutableStateOf("Not paired") }

    activity.onModelUriPicked = { uri ->
        importStatus = "Importing .litertlm bundle..."
        scope.launch {
            importStatus = try {
                val bundle = withContext(Dispatchers.IO) {
                    ModelBundleManager.importBundleFromUri(activity, uri) { copied, total ->
                        if (total > 0L) {
                            val pct = ((copied * 100L) / total).toInt()
                            activity.runOnUiThread { importStatus = "Importing... $pct%" }
                        }
                    }
                }
                offlineBundles = ModelBundleManager.listBundles(activity)
                "Imported ${bundle.name} (${String.format("%.2f", bundle.sizeGb)} GB)"
            } catch (e: Exception) {
                "Import failed: ${e.message}"
            }
        }
    }

    var allowAppsText by remember { mutableStateOf("") }
    var allowDomainsText by remember { mutableStateOf("") }

    var memoryFacts by remember { mutableStateOf<List<MemoryEntity>>(emptyList()) }
    var routines by remember { mutableStateOf<List<RoutineEntity>>(emptyList()) }
    var newFactText by remember { mutableStateOf("") }
    var approveFactChecked by remember { mutableStateOf(false) }

    fun currentPolicy(): PolicyGate {
        val apps = allowAppsText.split(",").map { it.trim() }.filter { it.isNotEmpty() }
        val domains = allowDomainsText.split(",").map { it.trim() }.filter { it.isNotEmpty() }
        return PolicyGate(basePolicyConfig, apps, domains)
    }

    Column(modifier = Modifier.fillMaxSize().padding(12.dp)) {
        val modeLabel = if (executionMode == AssistantForegroundService.MODE_OFFLINE) "Offline · Gemma 4 E2B" else "Connected · PC Plans"
        Text("Personal Assistant ($modeLabel)", style = MaterialTheme.typography.titleMedium)
        Spacer(Modifier.height(6.dp))
        PrimaryTabRow(selectedTabIndex = tabIndex) {
            Tab(selected = tabIndex == 0, onClick = { tabIndex = 0 }, text = { Text("Control") })
            Tab(selected = tabIndex == 1, onClick = { tabIndex = 1 }, text = { Text("Allowlist") })
            Tab(selected = tabIndex == 2, onClick = {
                tabIndex = 2
                scope.launch {
                    memoryFacts = withContext(Dispatchers.IO) { db.memoryDao().listAll() }
                    routines = withContext(Dispatchers.IO) { db.routineDao().listAll() }
                }
            }, text = { Text("Memory & Sync") })
        }
        Spacer(Modifier.height(8.dp))

        when (tabIndex) {
            0 -> Column(modifier = Modifier.verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                // Mode switch (interface stays identical; LLM backend swaps)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
                    if (executionMode == AssistantForegroundService.MODE_CONNECTED) {
                        Button(onClick = {}, modifier = Modifier.weight(1f)) { Text("Connected (PC)") }
                        OutlinedButton(onClick = { executionMode = AssistantForegroundService.MODE_OFFLINE }, modifier = Modifier.weight(1f)) { Text("Offline (E2B)") }
                    } else {
                        OutlinedButton(onClick = { executionMode = AssistantForegroundService.MODE_CONNECTED }, modifier = Modifier.weight(1f)) { Text("Connected (PC)") }
                        Button(onClick = {}, modifier = Modifier.weight(1f)) { Text("Offline (E2B)") }
                    }
                }

                Card(modifier = Modifier.fillMaxWidth()) {
                    Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        val svcReady = AssistantAccessibilityService.instance != null
                        Text("Accessibility Executor: ${if (svcReady) "ENABLED" else "DISABLED"}")
                        OutlinedButton(onClick = {
                            activity.startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
                        }) { Text("Open Accessibility Settings") }
                    }
                }

                if (executionMode == AssistantForegroundService.MODE_OFFLINE) {
                    Card(modifier = Modifier.fillMaxWidth()) {
                        Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                            Text("Offline Mode: Gemma 4 E2B (.litertlm) — simple 1-app tasks, max ${SimpleTaskGuard.OFFLINE_MAX_STEPS} steps")
                            Text(
                                "Phone RAM: ${String.format("%.1f", ramGb)} GB · ${if (fitsE2b) "Fits Gemma 4 E2B" else "Below recommended 6 GB RAM"}",
                                style = MaterialTheme.typography.bodySmall,
                            )
                            Text(
                                if (offlineBundles.isEmpty()) "No .litertlm bundle imported yet."
                                else "Installed: ${offlineBundles.joinToString { "${it.name} (${String.format("%.2f", it.sizeGb)} GB)" }}",
                                style = MaterialTheme.typography.bodySmall,
                            )
                            OutlinedButton(onClick = {
                                activity.modelPickerLauncher.launch(arrayOf("*/*"))
                            }) { Text("Import .litertlm Model File") }
                            if (importStatus.isNotEmpty()) Text(importStatus, style = MaterialTheme.typography.bodySmall)
                        }
                    }
                } else {
                    Card(modifier = Modifier.fillMaxWidth()) {
                        Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                            Text("Pair with PC (Tailscale IP / Loopback Only)")
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                OutlinedTextField(pcHost, { pcHost = it }, label = { Text("PC IP") }, modifier = Modifier.weight(2f), singleLine = true)
                                OutlinedTextField(pcPort, { pcPort = it }, label = { Text("Port") }, modifier = Modifier.weight(1f), singleLine = true)
                            }
                            OutlinedTextField(
                                pcToken,
                                { pcToken = it },
                                label = { Text("Pairing Token (saved in Android Keystore)") },
                                visualTransformation = PasswordVisualTransformation(),
                                modifier = Modifier.fillMaxWidth(),
                                singleLine = true,
                            )
                            Button(onClick = {
                                scope.launch {
                                    pairingStatus = try {
                                        val port = pcPort.toIntOrNull() ?: 8765
                                        KeystoreSecretBox.savePairingToken(activity, pcToken.trim())
                                        val client = PcClient(PcPairingConfig(pcHost.trim(), port, pcToken.trim()))
                                        val sha = withContext(Dispatchers.IO) { client.checkHealthAndPolicy() }
                                        "Paired OK (policy sha=${sha.take(10)}...)"
                                    } catch (e: Exception) {
                                        "Pairing failed: ${e.message}"
                                    }
                                }
                            }) { Text("Save & Verify Pairing") }
                            Text(pairingStatus, style = MaterialTheme.typography.bodySmall)
                        }
                    }
                }

                OutlinedTextField(
                    goalText,
                    { goalText = it },
                    label = { Text("Task goal (financial & OTP tasks refused automatically)") },
                    modifier = Modifier.fillMaxWidth(),
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
                    OutlinedButton(onClick = {
                        val activeCheck = {
                            TaskStateHolder.uiState.value.state in setOf(
                                AndroidTaskState.RUNNING,
                                AndroidTaskState.PAUSED,
                                AndroidTaskState.AWAITING_CONFIRMATION,
                            )
                        }
                        activity.onAudioPermissionGranted = { voiceController.startDictationOnce(activeCheck) }
                        activity.audioPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
                    }) { Text("Speak Goal") }
                    OutlinedButton(onClick = {
                        val activeCheck = {
                            TaskStateHolder.uiState.value.state in setOf(
                                AndroidTaskState.RUNNING,
                                AndroidTaskState.PAUSED,
                                AndroidTaskState.AWAITING_CONFIRMATION,
                            )
                        }
                        if (!voiceGuardOn) {
                            activity.onAudioPermissionGranted = {
                                voiceGuardOn = true
                                voiceController.startKeywordGuard(activeCheck)
                            }
                            activity.audioPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
                        } else {
                            voiceGuardOn = false
                            voiceController.stop()
                        }
                    }) { Text(if (voiceGuardOn) "Voice Guard: ON" else "Voice Guard: OFF") }
                }
                Text(voiceStatus, style = MaterialTheme.typography.bodySmall)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(onClick = {
                        val policy = currentPolicy()
                        val apps = policy.userAllowlistApps.toList()
                        val intake = if (executionMode == AssistantForegroundService.MODE_OFFLINE) {
                            SimpleTaskGuard.checkOfflineEligibility(goalText, policy, apps)
                        } else {
                            policy.checkIntake(goalText)
                        }
                        if (intake.decision != PolicyDecision.ALLOW) {
                            TaskStateHolder.refuse(goalText, intake.reason)
                        } else {
                            TaskStateHolder.setProposal(
                                taskId = UUID.randomUUID().toString(),
                                goal = goalText.trim(),
                                allowedApps = apps,
                                allowedDomains = policy.userAllowlistDomains.toList(),
                                plannedSteps = if (executionMode == AssistantForegroundService.MODE_OFFLINE) {
                                    listOf("Foreground policy check", "Fresh screenshot", "Local Gemma 4 E2B plan (max ${SimpleTaskGuard.OFFLINE_MAX_STEPS} steps)")
                                } else {
                                    listOf("Foreground policy check", "Fresh screenshot", "PC plan via Tailscale + on-phone policy check")
                                },
                            )
                        }
                        goalText = ""
                    }) { Text("Submit Goal") }

                    Button(
                        enabled = ui.state == AndroidTaskState.AWAITING_APPROVAL,
                        onClick = {
                            val tid = ui.taskId ?: return@Button
                            TaskStateHolder.markApprovedRunning()
                            AssistantForegroundService.start(
                                context = activity,
                                mode = executionMode,
                                taskId = tid,
                                goal = ui.goal,
                                allowedApps = ui.allowedApps,
                                allowedDomains = ui.allowedDomains,
                                pcHost = pcHost.trim(),
                                pcPort = pcPort.toIntOrNull() ?: 8765,
                                modelPath = offlineBundles.firstOrNull()?.file?.absolutePath,
                            )
                        },
                    ) { Text("Approve & Start") }
                }

                Text("State: ${ui.state.label} | Steps: ${ui.executedSteps}/${ui.maxSteps}")
                if (ui.statusNote.isNotEmpty()) Text(ui.statusNote, style = MaterialTheme.typography.bodySmall)

                Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    Button(onClick = { TaskStateHolder.pause() }, modifier = Modifier.weight(1f)) { Text("Pause") }
                    Button(onClick = { TaskStateHolder.resume() }, modifier = Modifier.weight(1f)) { Text("Resume") }
                    Button(
                        onClick = { TaskStateHolder.stop() },
                        colors = ButtonDefaults.buttonColors(containerColor = Color(0xFFB43C3C)),
                        modifier = Modifier.weight(1f),
                    ) { Text("Stop") }
                    Button(
                        onClick = { TaskStateHolder.discard() },
                        colors = ButtonDefaults.buttonColors(containerColor = Color(0xFF8E2424)),
                        modifier = Modifier.weight(1f),
                    ) { Text("Discard") }
                }

                Card(modifier = Modifier.fillMaxWidth()) {
                    Column(modifier = Modifier.padding(10.dp)) {
                        Text("Log", style = MaterialTheme.typography.labelLarge)
                        ui.logs.takeLast(12).forEach { line ->
                            Text(line, style = MaterialTheme.typography.bodySmall)
                        }
                    }
                }
            }

            1 -> Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("Default Deny: only listed apps and domains may be used. Banking, UPI, wallet, trading, and payment apps stay blocked even if listed here.")
                OutlinedTextField(
                    allowAppsText,
                    { allowAppsText = it },
                    label = { Text("Allowed Android packages (comma-separated)") },
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    allowDomainsText,
                    { allowDomainsText = it },
                    label = { Text("Allowed browser domains (comma-separated)") },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            2 -> Column(modifier = Modifier.verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = {
                    scope.launch {
                        try {
                            val client = PcClient(PcPairingConfig(pcHost.trim(), pcPort.toIntOrNull() ?: 8765, pcToken.trim()))
                            val data = withContext(Dispatchers.IO) { client.syncPull() }
                            val memArr = data.optJSONArray("memory")
                            val memEntities = mutableListOf<MemoryEntity>()
                            if (memArr != null) {
                                for (i in 0 until memArr.length()) {
                                    val o = memArr.getJSONObject(i)
                                    memEntities.add(
                                        MemoryEntity(
                                            memoryId = o.getString("memory_id"),
                                            content = o.getString("content"),
                                            tagsJson = o.optJSONArray("tags")?.toString() ?: "[]",
                                            source = o.optString("source", "user"),
                                            createdAt = o.optString("created_at", ""),
                                            updatedAt = o.optString("updated_at", ""),
                                            version = o.optInt("version", 1),
                                            sourceDevice = o.optString("source_device", "desktop"),
                                        )
                                    )
                                }
                            }
                            withContext(Dispatchers.IO) { db.memoryDao().upsertAll(memEntities) }
                            memoryFacts = withContext(Dispatchers.IO) { db.memoryDao().listAll() }
                            TaskStateHolder.appendLog("[sync] Pulled ${memEntities.size} memory facts from PC.")
                        } catch (e: Exception) {
                            TaskStateHolder.appendLog("[sync] Failed: ${e.message}")
                        }
                    }
                }) { Text("Sync Memory & Routines from PC") }

                OutlinedTextField(newFactText, { newFactText = it }, label = { Text("Add approved memory fact") }, modifier = Modifier.fillMaxWidth())
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Checkbox(checked = approveFactChecked, onCheckedChange = { approveFactChecked = it })
                    Text("I explicitly approve saving this (no secrets)")
                }
                Button(enabled = approveFactChecked && newFactText.isNotBlank(), onClick = {
                    val candidate = newFactText.trim()
                    val secret = MemoryGuard.detectSecret(candidate)
                    if (secret != null) {
                        TaskStateHolder.appendLog("[memory] Refused to save secret ($secret).")
                        return@Button
                    }
                    scope.launch {
                        val fact = MemoryEntity(
                            memoryId = UUID.randomUUID().toString(),
                            content = candidate,
                            tagsJson = "[]",
                            source = "user",
                            createdAt = System.currentTimeMillis().toString(),
                            updatedAt = System.currentTimeMillis().toString(),
                        )
                        withContext(Dispatchers.IO) { db.memoryDao().upsertAll(listOf(fact)) }
                        memoryFacts = withContext(Dispatchers.IO) { db.memoryDao().listAll() }
                        newFactText = ""
                        approveFactChecked = false
                    }
                }) { Text("Save Fact") }

                Text("Memory (${memoryFacts.size})", style = MaterialTheme.typography.labelLarge)
                memoryFacts.forEach { f ->
                    Row(modifier = Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                        Text(f.content, modifier = Modifier.weight(1f), style = MaterialTheme.typography.bodySmall)
                        OutlinedButton(onClick = {
                            scope.launch {
                                withContext(Dispatchers.IO) { db.memoryDao().deleteById(f.memoryId) }
                                memoryFacts = withContext(Dispatchers.IO) { db.memoryDao().listAll() }
                            }
                        }) { Text("Del") }
                    }
                }
                Text("Routines (${routines.size})", style = MaterialTheme.typography.labelLarge)
                routines.forEach { r -> Text("${r.name}: ${r.goal}", style = MaterialTheme.typography.bodySmall) }
            }
        }
    }

    ui.pendingConfirmation?.let { pending ->
        AlertDialog(
            onDismissRequest = { TaskStateHolder.resolveConfirmation(false) },
            title = { Text("Confirm Sensitive Action") },
            text = { Text("Rule: ${pending.verdict.rule}\n${pending.action.type} '${pending.action.target}'\n${pending.action.reason}") },
            confirmButton = {
                Button(onClick = { TaskStateHolder.resolveConfirmation(true) }) { Text("Allow") }
            },
            dismissButton = {
                OutlinedButton(onClick = { TaskStateHolder.resolveConfirmation(false) }) { Text("Deny") }
            },
        )
    }
}
