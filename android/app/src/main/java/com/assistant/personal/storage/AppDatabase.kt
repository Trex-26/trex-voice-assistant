package com.assistant.personal.storage

import android.content.Context
import androidx.room.Database
import androidx.room.Room
import androidx.room.RoomDatabase
import androidx.sqlite.db.SupportSQLiteDatabase
import net.zetetic.database.sqlcipher.SupportOpenHelperFactory

@Database(
    entities = [
        TaskEntity::class,
        StepEntity::class,
        MessageEntity::class,
        MemoryEntity::class,
        RoutineEntity::class,
    ],
    version = 1,
    exportSchema = false,
)
abstract class AppDatabase : RoomDatabase() {
    abstract fun taskDao(): TaskDao
    abstract fun memoryDao(): MemoryDao
    abstract fun routineDao(): RoutineDao

    companion object {
        @Volatile
        private var INSTANCE: AppDatabase? = null

        fun getInstance(context: Context): AppDatabase {
            return INSTANCE ?: synchronized(this) {
                INSTANCE ?: buildEncrypted(context.applicationContext).also { INSTANCE = it }
            }
        }

        private fun buildEncrypted(appContext: Context): AppDatabase {
            System.loadLibrary("sqlcipher")
            val passphrase = KeystoreSecretBox.getOrCreateDbPassphrase(appContext)
            val factory = SupportOpenHelperFactory(passphrase)
            val dbFile = appContext.getDatabasePath("assistant_encrypted.db")
            return Room.databaseBuilder(appContext, AppDatabase::class.java, dbFile.absolutePath)
                .openHelperFactory(factory)
                .addCallback(object : Callback() {
                    override fun onOpen(db: SupportSQLiteDatabase) {
                        super.onOpen(db)
                        db.execSQL("PRAGMA foreign_keys = ON;")
                        db.execSQL("PRAGMA secure_delete = ON;")
                    }
                })
                .build()
        }
    }
}
