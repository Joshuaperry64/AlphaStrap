package com.perryit.alphastrap

import android.os.Handler
import android.os.Looper
import android.util.Base64
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.net.URLEncoder
import java.util.concurrent.TimeUnit

class ModalLiveClient(
    private val onState: (connected: Boolean, label: String) -> Unit,
    private val onTranscript: (speaker: String, text: String) -> Unit,
    private val onAudioBytes: (mode: String, bytes: ByteArray) -> Unit,
    private val onInterrupted: () -> Unit,
    private val onWakeWord: (String, String) -> Unit,
    private val onError: (String) -> Unit,
) {
    companion object {
        val GEMINI_FALLBACK_MODELS = listOf(
            "gemini-3.8-live",
            "gemini-2.5-flash-native-audio-latest",
            "gemini-3.1-flash-live-preview",
        )
    }

    private val wsClient = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    private val mainHandler = Handler(Looper.getMainLooper())
    private var webSocket: WebSocket? = null
    private var baseUrl: String = ""
    private var preferredMode: String = "gemini-live"
    private var activeMode: String = "gemini-live"
    private var customSystemPrompt: String = ""
    private var customProactiveSec: Int = 45
    private var geminiModelIdx: Int = 0
    private var userWantsConnected: Boolean = false
    private var reconnectScheduled: Boolean = false

    fun connect(
        gatewayBaseUrl: String,
        mode: String,
        systemPrompt: String = "",
        proactiveSec: Int = 45,
    ) {
        userWantsConnected = true
        baseUrl = gatewayBaseUrl.trim().trimEnd('/')
        preferredMode = mode
        activeMode = mode
        customSystemPrompt = systemPrompt.trim()
        customProactiveSec = proactiveSec
        geminiModelIdx = 0
        openCurrentSocket()
    }

    private fun openCurrentSocket() {
        if (!userWantsConnected) return
        closeSocketOnly()

        val wsBase = when {
            baseUrl.startsWith("https://") -> "wss://" + baseUrl.removePrefix("https://")
            baseUrl.startsWith("http://") -> "ws://" + baseUrl.removePrefix("http://")
            baseUrl.startsWith("ws://") || baseUrl.startsWith("wss://") -> baseUrl
            else -> "wss://$baseUrl"
        }

        val fullUrl = if (activeMode == "local-live") {
            "$wsBase/ws/local-live"
        } else {
            val m = GEMINI_FALLBACK_MODELS[geminiModelIdx % GEMINI_FALLBACK_MODELS.size]
            val enc = URLEncoder.encode(m, "UTF-8")
            val sb = StringBuilder("$wsBase/ws/gemini-live?model=$enc&proactive_sec=$customProactiveSec")
            if (customSystemPrompt.isNotEmpty()) {
                sb.append("&system=").append(URLEncoder.encode(customSystemPrompt, "UTF-8"))
            }
            sb.toString()
        }

        val label = if (activeMode == "local-live") "local-live" else GEMINI_FALLBACK_MODELS[geminiModelIdx % GEMINI_FALLBACK_MODELS.size]
        onState(false, "Connecting ($label)...")

        val req = Request.Builder().url(fullUrl).build()
        webSocket = wsClient.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                onState(true, "WS Open ($label)")
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                onAudioBytes(activeMode, bytes.toByteArray())
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                try {
                    val j = JSONObject(text)
                    when (j.optString("type")) {
                        "ready" -> onState(true, "LIVE (${j.optString("model", activeMode)})")
                        "interrupted" -> onInterrupted()
                        "wake_word" -> onWakeWord(
                            j.optString("word", "alpha alpha"),
                            j.optString("action", "start"),
                        )
                        "transcript_in" -> onTranscript("You", j.optString("text"))
                        "transcript_out" -> onTranscript("Alpha", j.optString("text"))
                        "error" -> {
                            val detail = j.optString("detail", "Unknown WS error")
                            onError(detail)
                            scheduleFallbackReconnect()
                        }
                    }
                } catch (_: Exception) {
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                onState(false, "Reconnecting...")
                onError(t.message ?: "WebSocket failure")
                scheduleFallbackReconnect()
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                if (userWantsConnected && code != 1000) {
                    scheduleFallbackReconnect()
                } else {
                    onState(false, "Disconnected")
                }
            }
        })
    }

    private fun scheduleFallbackReconnect() {
        if (!userWantsConnected || reconnectScheduled) return
        reconnectScheduled = true
        if (activeMode == "gemini-live") {
            if (geminiModelIdx + 1 < GEMINI_FALLBACK_MODELS.size) {
                geminiModelIdx++
            } else {
                // All Gemini Live models failed -> fall back to self-hosted AlphaLLM on Modal GPU
                activeMode = "local-live"
                geminiModelIdx = 0
            }
        } else if (preferredMode == "gemini-live") {
            // Cycle back to primary Gemini Live after local-live retry
            activeMode = "gemini-live"
            geminiModelIdx = 0
        }
        val nextLabel = if (activeMode == "local-live") "local-live (AlphaLLM)" else GEMINI_FALLBACK_MODELS[geminiModelIdx]
        onTranscript("System", "Auto-reconnect switching to $nextLabel...")
        mainHandler.postDelayed({
            reconnectScheduled = false
            if (userWantsConnected) openCurrentSocket()
        }, 1500)
    }

    fun sendPcm(pcm: ByteArray) {
        webSocket?.send(pcm.toByteString())
    }

    fun sendVideoJpeg(jpeg: ByteArray) {
        if (jpeg.isEmpty()) return
        val b64 = Base64.encodeToString(jpeg, Base64.NO_WRAP)
        val payload = JSONObject().put("type", "video").put("data", b64).toString()
        webSocket?.send(payload)
    }

    fun sendText(text: String) {
        val clean = text.trim()
        if (clean.isEmpty()) return
        val payload = JSONObject().put("type", "text").put("text", clean).toString()
        webSocket?.send(payload)
    }

    fun sendMemorySync(memoryJson: String) {
        if (memoryJson.isBlank()) return
        try {
            val payload = JSONObject()
                .put("type", "sync_memory")
                .put("data", JSONObject(memoryJson))
                .toString()
            webSocket?.send(payload)
        } catch (_: Exception) {
        }
    }

    private fun closeSocketOnly() {
        try {
            webSocket?.close(1000, "Switching")
        } catch (_: Exception) {
        }
        webSocket = null
    }

    fun disconnect() {
        userWantsConnected = false
        reconnectScheduled = false
        mainHandler.removeCallbacksAndMessages(null)
        closeSocketOnly()
        onState(false, "Disconnected")
    }
}
