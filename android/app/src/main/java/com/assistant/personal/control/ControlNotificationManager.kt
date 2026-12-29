package com.assistant.personal.control

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.core.app.NotificationCompat

class ControlActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            ACTION_PAUSE -> TaskStateHolder.pause()
            ACTION_RESUME -> TaskStateHolder.resume()
            ACTION_STOP -> TaskStateHolder.stop("Stopped from notification")
            ACTION_DISCARD -> TaskStateHolder.discard()
        }
    }

    companion object {
        const val ACTION_PAUSE = "com.assistant.personal.ACTION_PAUSE"
        const val ACTION_RESUME = "com.assistant.personal.ACTION_RESUME"
        const val ACTION_STOP = "com.assistant.personal.ACTION_STOP"
        const val ACTION_DISCARD = "com.assistant.personal.ACTION_DISCARD"
    }
}

object ControlNotificationManager {
    const val CHANNEL_ID = "assistant_controls"
    const val NOTIFICATION_ID = 4101

    fun ensureChannel(context: Context) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = context.getSystemService(NotificationManager::class.java) ?: return
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Assistant Task Controls",
                NotificationManager.IMPORTANCE_LOW,
            ).apply {
                description = "Persistent Pause, Resume, Stop, and Discard buttons (never go through LLM)"
                setShowBadge(false)
            }
            nm.createNotificationChannel(channel)
        }
    }

    private fun actionIntent(context: Context, action: String, reqCode: Int): PendingIntent {
        val intent = Intent(context, ControlActionReceiver::class.java).setAction(action)
        return PendingIntent.getBroadcast(
            context,
            reqCode,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    fun buildNotification(context: Context, snapshot: TaskUiSnapshot): Notification {
        ensureChannel(context)
        val isPaused = snapshot.state == AndroidTaskState.PAUSED
        val toggleAction = if (isPaused) {
            NotificationCompat.Action(0, "Resume", actionIntent(context, ControlActionReceiver.ACTION_RESUME, 2))
        } else {
            NotificationCompat.Action(0, "Pause", actionIntent(context, ControlActionReceiver.ACTION_PAUSE, 1))
        }
        return NotificationCompat.Builder(context, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_menu_compass)
            .setContentTitle("Assistant: ${snapshot.state.label} (${snapshot.executedSteps}/${snapshot.maxSteps})")
            .setContentText(snapshot.statusNote.ifBlank { snapshot.goal.ifBlank { "Ready" } })
            .setOngoing(snapshot.state == AndroidTaskState.RUNNING || snapshot.state == AndroidTaskState.PAUSED)
            .setOnlyAlertOnce(true)
            .addAction(toggleAction)
            .addAction(0, "Stop", actionIntent(context, ControlActionReceiver.ACTION_STOP, 3))
            .addAction(0, "Discard", actionIntent(context, ControlActionReceiver.ACTION_DISCARD, 4))
            .build()
    }

    fun showOrUpdate(context: Context, snapshot: TaskUiSnapshot) {
        val nm = context.getSystemService(NotificationManager::class.java) ?: return
        try {
            nm.notify(NOTIFICATION_ID, buildNotification(context, snapshot))
        } catch (_: SecurityException) {
            // POST_NOTIFICATIONS not yet granted on Android 13+
        }
    }
}
