package com.perryit.alphastrap

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.NoiseSuppressor
import android.util.Base64
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.sqrt

class WakeWordListener(
    private val gatewayUrlProvider: () -> String,
    private val onWakeAlpha: () -> Unit,
    private val onStatus: (String) -> Unit,
) {
    private val active = AtomicBoolean(false)
    private var workerThread: Thread? = null
    @Volatile private var activeRec: AudioRecord? = null
    private val http = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .build()

    @SuppressLint("MissingPermission")
    fun start() {
        if (active.getAndSet(true)) return
        workerThread = Thread {
            val sampleRate = 16000
            val minBuf = AudioRecord.getMinBufferSize(
                sampleRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            )
            val chunkBytes = 3200 // 100ms @ 16kHz 16-bit mono
            val rec = AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                sampleRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                maxOf(minBuf * 2, chunkBytes * 2),
            )
            activeRec = rec
            val aec = if (AcousticEchoCanceler.isAvailable()) {
                AcousticEchoCanceler.create(rec.audioSessionId)?.apply { enabled = true }
            } else null
            val ns = if (NoiseSuppressor.isAvailable()) {
                NoiseSuppressor.create(rec.audioSessionId)?.apply { enabled = true }
            } else null

            try {
                rec.startRecording()
                onStatus("Silent wake listener active ('alpha')")
                val buf = ByteArray(chunkBytes)
                val speechBuf = ByteArrayOutputStream()
                var inSpeech = false
                var silenceChunks = 0

                while (active.get()) {
                    val read = rec.read(buf, 0, buf.size)
                    if (read <= 0) continue
                    val rms = pcm16Rms(buf, read)

                    if (rms >= 450.0) {
                        inSpeech = true
                        silenceChunks = 0
                        if (speechBuf.size() < 96000) { // cap at 3s
                            speechBuf.write(buf, 0, read)
                        }
                    } else if (inSpeech) {
                        speechBuf.write(buf, 0, read)
                        silenceChunks++
                        if (silenceChunks >= 5 || speechBuf.size() >= 96000) {
                            val clip = speechBuf.toByteArray()
                            speechBuf.reset()
                            inSpeech = false
                            silenceChunks = 0
                            if (clip.size >= 12800 && checkWakeOnModal(clip)) { // >= 0.4s
                                active.set(false)
                                onWakeAlpha()
                                break
                            }
                        }
                    }
                }
            } catch (e: Exception) {
                onStatus("Wake listener err: ${e.message}")
            } finally {
                activeRec = null
                try {
                    aec?.release()
                    ns?.release()
                    rec.stop()
                    rec.release()
                } catch (_: Exception) {
                }
            }
        }.apply {
            isDaemon = true
            start()
        }
    }

    fun stop() {
        active.set(false)
        try {
            activeRec?.stop()
            activeRec?.release()
        } catch (_: Exception) {
        }
        activeRec = null
        try {
            workerThread?.join(500)
        } catch (_: Exception) {
        }
        workerThread = null
    }

    private fun pcm16Rms(bytes: ByteArray, len: Int): Double {
        val count = len / 2
        if (count == 0) return 0.0
        var sumSq = 0.0
        var i = 0
        while (i + 1 < len) {
            val lo = bytes[i].toInt() and 0xFF
            val hi = bytes[i + 1].toInt()
            val sample = (hi shl 8) or lo
            sumSq += sample * sample.toDouble()
            i += 2
        }
        return sqrt(sumSq / count)
    }

    private fun checkWakeOnModal(pcm: ByteArray): Boolean {
        val base = gatewayUrlProvider().trim().trimEnd('/')
        if (base.isEmpty()) return false
        return try {
            val b64 = Base64.encodeToString(pcm, Base64.NO_WRAP)
            val bodyJson = JSONObject().put("audio_b64", b64).toString()
            val req = Request.Builder()
                .url("$base/v1/wake_check")
                .post(bodyJson.toRequestBody("application/json".toMediaType()))
                .build()
            http.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return false
                val j = JSONObject(resp.body?.string().orEmpty())
                j.optBoolean("wake", false)
            }
        } catch (_: Exception) {
            false
        }
    }
}
