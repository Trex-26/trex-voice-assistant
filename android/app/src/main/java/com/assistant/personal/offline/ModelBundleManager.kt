package com.assistant.personal.offline

import android.app.ActivityManager
import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import java.io.File
import java.io.FileOutputStream

data class LocalModelBundle(
    val file: File,
    val name: String,
    val sizeBytes: Long,
) {
    val sizeGb: Double get() = sizeBytes / (1024.0 * 1024.0 * 1024.0)
}

/**
 * Manages user-imported .litertlm bundles in app-private storage (filesDir/models/).
 * Avoids bundling multi-GB weights in the APK and needs no MANAGE_EXTERNAL_STORAGE permission.
 */
object ModelBundleManager {
    private const val MODELS_DIR_NAME = "models"
    const val RECOMMENDED_MODEL_NAME = "gemma-4-E2B-it.litertlm"
    const val MIN_RAM_GB_FOR_E2B = 6.0

    fun modelsDir(context: Context): File =
        File(context.filesDir, MODELS_DIR_NAME).apply { mkdirs() }

    fun listBundles(context: Context): List<LocalModelBundle> {
        val dir = modelsDir(context)
        return dir.listFiles()
            ?.filter { it.isFile && it.name.endsWith(".litertlm", ignoreCase = true) && it.length() > 0L }
            ?.sortedBy { it.name.lowercase() }
            ?.map { LocalModelBundle(it, it.name, it.length()) }
            ?: emptyList()
    }

    fun totalDeviceRamGb(context: Context): Double {
        val am = context.getSystemService(ActivityManager::class.java) ?: return 0.0
        val info = ActivityManager.MemoryInfo()
        am.getMemoryInfo(info)
        return info.totalMem / (1024.0 * 1024.0 * 1024.0)
    }

    fun fitsE2bOnDevice(context: Context): Boolean = totalDeviceRamGb(context) >= MIN_RAM_GB_FOR_E2B

    fun importBundleFromUri(
        context: Context,
        uri: Uri,
        onProgress: (bytesCopied: Long, totalBytes: Long) -> Unit = { _, _ -> },
    ): LocalModelBundle {
        var displayName = RECOMMENDED_MODEL_NAME
        var totalSize = -1L
        context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE), null, null, null)?.use { cursor ->
            if (cursor.moveToFirst()) {
                val nameIdx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                val sizeIdx = cursor.getColumnIndex(OpenableColumns.SIZE)
                if (nameIdx >= 0) cursor.getString(nameIdx)?.let { displayName = it }
                if (sizeIdx >= 0 && !cursor.isNull(sizeIdx)) totalSize = cursor.getLong(sizeIdx)
            }
        }
        val safeName = File(displayName).name
        require(safeName.endsWith(".litertlm", ignoreCase = true)) {
            "Selected file must end with .litertlm (got '$safeName')"
        }

        val dest = File(modelsDir(context), safeName)
        val tmp = File(modelsDir(context), "$safeName.part")
        try {
            val input = context.contentResolver.openInputStream(uri)
                ?: throw IllegalStateException("Cannot open selected model file")
            input.use { src ->
                FileOutputStream(tmp).use { out ->
                    val buf = ByteArray(256 * 1024)
                    var copied = 0L
                    while (true) {
                        val read = src.read(buf)
                        if (read <= 0) break
                        out.write(buf, 0, read)
                        copied += read
                        onProgress(copied, totalSize)
                    }
                }
            }
            if (dest.exists()) dest.delete()
            if (!tmp.renameTo(dest)) {
                tmp.copyTo(dest, overwrite = true)
                tmp.delete()
            }
        } catch (e: Exception) {
            tmp.delete()
            throw e
        }
        return LocalModelBundle(dest, dest.name, dest.length())
    }

    fun deleteBundle(bundle: LocalModelBundle): Boolean = bundle.file.delete()
}
