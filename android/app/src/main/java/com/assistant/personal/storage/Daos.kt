package com.assistant.personal.storage

import androidx.room.Dao
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.Query

@Dao
interface TaskDao {
    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsertTask(task: TaskEntity)

    @Query("SELECT * FROM tasks ORDER BY updatedAt DESC")
    suspend fun listTasks(): List<TaskEntity>

    @Query("DELETE FROM tasks WHERE taskId = :taskId")
    suspend fun deleteTaskById(taskId: String)

    @Insert
    suspend fun insertStep(step: StepEntity)

    @Query("SELECT * FROM steps WHERE taskId = :taskId ORDER BY id ASC")
    suspend fun listSteps(taskId: String): List<StepEntity>

    @Insert
    suspend fun insertMessage(message: MessageEntity)

    @Query("SELECT * FROM messages WHERE taskId = :taskId ORDER BY id ASC")
    suspend fun listMessages(taskId: String): List<MessageEntity>
}

@Dao
interface MemoryDao {
    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsertAll(items: List<MemoryEntity>)

    @Query("SELECT * FROM memory ORDER BY updatedAt DESC")
    suspend fun listAll(): List<MemoryEntity>

    @Query("DELETE FROM memory WHERE memoryId = :memoryId")
    suspend fun deleteById(memoryId: String)
}

@Dao
interface RoutineDao {
    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsertAll(items: List<RoutineEntity>)

    @Query("SELECT * FROM routines ORDER BY updatedAt DESC")
    suspend fun listAll(): List<RoutineEntity>

    @Query("DELETE FROM routines WHERE routineId = :routineId")
    suspend fun deleteById(routineId: String)
}
