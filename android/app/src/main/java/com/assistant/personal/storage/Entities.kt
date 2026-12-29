package com.assistant.personal.storage

import androidx.room.Entity
import androidx.room.ForeignKey
import androidx.room.Index
import androidx.room.PrimaryKey

@Entity(tableName = "tasks")
data class TaskEntity(
    @PrimaryKey val taskId: String,
    val goal: String,
    val state: String,
    val planJson: String?,
    val approvedAppsJson: String,
    val approvedDomainsJson: String,
    val createdAt: String,
    val updatedAt: String,
    val endReason: String = "",
    val version: Int = 1,
    val sourceDevice: String = "android",
)

@Entity(
    tableName = "steps",
    foreignKeys = [
        ForeignKey(
            entity = TaskEntity::class,
            parentColumns = ["taskId"],
            childColumns = ["taskId"],
            onDelete = ForeignKey.CASCADE,
        )
    ],
    indices = [Index("taskId")],
)
data class StepEntity(
    @PrimaryKey(autoGenerate = true) val id: Long = 0,
    val taskId: String,
    val stepNumber: Int,
    val actionJson: String?,
    val policyRule: String?,
    val executed: Boolean,
    val note: String,
    val timestamp: String,
)

@Entity(
    tableName = "messages",
    foreignKeys = [
        ForeignKey(
            entity = TaskEntity::class,
            parentColumns = ["taskId"],
            childColumns = ["taskId"],
            onDelete = ForeignKey.CASCADE,
        )
    ],
    indices = [Index("taskId")],
)
data class MessageEntity(
    @PrimaryKey(autoGenerate = true) val id: Long = 0,
    val taskId: String,
    val role: String,
    val content: String,
    val timestamp: String,
)

@Entity(tableName = "memory")
data class MemoryEntity(
    @PrimaryKey val memoryId: String,
    val content: String,
    val tagsJson: String,
    val source: String,
    val createdAt: String,
    val updatedAt: String,
    val version: Int = 1,
    val sourceDevice: String = "android",
)

@Entity(tableName = "routines")
data class RoutineEntity(
    @PrimaryKey val routineId: String,
    val name: String,
    val goal: String,
    val allowedAppsJson: String,
    val allowedDomainsJson: String,
    val stepsJson: String,
    val createdAt: String,
    val updatedAt: String,
    val version: Int = 1,
    val sourceDevice: String = "android",
)
