package com.perryit.alphastrap

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaPlayer
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean

class LiveAudioEngine(private val context: Context) {

    private val recording = AtomicBoolean(false)
    private var recordThread: Thread? = null
    private var audioRecord: AudioRecord? = null
    private var aec: AcousticEchoCanceler? = null
    private var ns: NoiseSuppressor? = null

    private var audioTrack: AudioTrack? = null
    private var mediaPlayer: MediaPlayer? = null
    private val trackLock = Any()

    @Suppress("DEPRECATION")
    fun enableBluetoothScoRouting(): String {
        val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return "No AudioManager"
        am.mode = AudioManager.MODE_IN_COMMUNICATION
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val btDev = am.availableCommunicationDevices.firstOrNull {
                it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || it.type == AudioDeviceInfo.TYPE_BLE_HEADSET
            }
            if (btDev != null) {
                am.isSpeakerphoneOn = false
                val ok = am.setCommunicationDevice(btDev)
                return "BT Comm Device (${btDev.productName}): $ok"
            }
            val spk = am.availableCommunicationDevices.firstOrNull {
                it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER
            }
            if (spk != null) {
                am.setCommunicationDevice(spk)
            }
            am.isSpeakerphoneOn = true
            return "Phone Speakerphone (no BT headset)"
        }
        val hasBtHeadset = am.getDevices(AudioManager.GET_DEVICES_OUTPUTS).any {
            it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || it.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP
        }
        if (hasBtHeadset && am.isBluetoothScoAvailableOffCall) {
            return try {
                am.isSpeakerphoneOn = false
                am.startBluetoothSco()
                am.isBluetoothScoOn = true
                "BT SCO started"
            } catch (e: Exception) {
                am.isSpeakerphoneOn = true
                "BT SCO err (fallback speaker): ${e.message}"
            }
        }
        am.isBluetoothScoOn = false
        am.isSpeakerphoneOn = true
        return "Phone Speakerphone"
    }

    @Suppress("DEPRECATION")
    fun disableBluetoothScoRouting() {
        val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                am.clearCommunicationDevice()
            }
            am.isBluetoothScoOn = false
            am.stopBluetoothSco()
            am.mode = AudioManager.MODE_NORMAL
        } catch (_: Exception) {
        }
    }

    @SuppressLint("MissingPermission")
    fun startMic(onPcmChunk: (ByteArray) -> Unit) {
        if (recording.getAndSet(true)) return

        val sampleRate = 16000
        val minBuf = AudioRecord.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        val chunkBytes = 3200 // 100ms @ 16kHz 16-bit mono
        val bufSize = maxOf(minBuf * 2, chunkBytes * 2)

        var rec = AudioRecord(
            MediaRecorder.AudioSource.VOICE_COMMUNICATION,
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            bufSize,
        )
        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            try { rec.release() } catch (_: Exception) {}
            rec = AudioRecord(
                MediaRecorder.AudioSource.MIC,
                sampleRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                bufSize,
            )
        }
        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            try { rec.release() } catch (_: Exception) {}
            recording.set(false)
            return
        }
        audioRecord = rec

        if (AcousticEchoCanceler.isAvailable()) {
            aec = AcousticEchoCanceler.create(rec.audioSessionId)?.apply { enabled = true }
        }
        if (NoiseSuppressor.isAvailable()) {
            ns = NoiseSuppressor.create(rec.audioSessionId)?.apply { enabled = true }
        }

        rec.startRecording()
        recordThread = Thread {
            val buf = ByteArray(chunkBytes)
            while (recording.get()) {
                val read = rec.read(buf, 0, buf.size)
                if (read > 0) {
                    onPcmChunk(buf.copyOf(read))
                }
            }
        }.apply {
            isDaemon = true
            start()
        }
    }

    fun stopMic() {
        recording.set(false)
        try {
            recordThread?.join(300)
        } catch (_: Exception) {
        }
        recordThread = null
        try {
            aec?.release()
            ns?.release()
            audioRecord?.stop()
            audioRecord?.release()
        } catch (_: Exception) {
        }
        aec = null
        ns = null
        audioRecord = null
    }

    fun playPcm24k(pcmBytes: ByteArray) {
        if (pcmBytes.isEmpty()) return
        synchronized(trackLock) {
            var track = audioTrack ?: createPcm24kTrack().also { audioTrack = it }
            if (track.state != AudioTrack.STATE_INITIALIZED) {
                try { track.release() } catch (_: Exception) {}
                track = createPcm24kTrack().also { audioTrack = it }
            }
            if (track.playState != AudioTrack.PLAYSTATE_PLAYING) {
                track.play()
            }
            val written = track.write(pcmBytes, 0, pcmBytes.size)
            if (written < 0) {
                try { track.release() } catch (_: Exception) {}
                track = createPcm24kTrack().also { audioTrack = it }
                track.play()
                track.write(pcmBytes, 0, pcmBytes.size)
            }
        }
    }

    private fun createPcm24kTrack(): AudioTrack {
        val sampleRate = 24000
        val minBuf = AudioTrack.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        return AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(sampleRate)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build()
            )
            .setBufferSizeInBytes(maxOf(minBuf * 2, 16384))
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()
    }

    fun playMp3Bytes(mp3Bytes: ByteArray) {
        if (mp3Bytes.isEmpty()) return
        interruptPlayback()
        try {
            val tmp = File.createTempFile("alpha_tts_", ".mp3", context.cacheDir)
            tmp.writeBytes(mp3Bytes)
            val mp = MediaPlayer().apply {
                setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build()
                )
                setDataSource(tmp.absolutePath)
                setOnCompletionListener {
                    it.release()
                    tmp.delete()
                }
                prepare()
                start()
            }
            mediaPlayer = mp
        } catch (_: Exception) {
        }
    }

    fun interruptPlayback() {
        synchronized(trackLock) {
            try {
                audioTrack?.pause()
                audioTrack?.flush()
            } catch (_: Exception) {
            }
        }
        try {
            mediaPlayer?.stop()
            mediaPlayer?.release()
        } catch (_: Exception) {
        }
        mediaPlayer = null
    }

    fun release() {
        stopMic()
        interruptPlayback()
        disableBluetoothScoRouting()
        synchronized(trackLock) {
            try {
                audioTrack?.release()
            } catch (_: Exception) {
            }
            audioTrack = null
        }
    }
}
