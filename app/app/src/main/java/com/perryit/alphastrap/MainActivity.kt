package com.perryit.alphastrap

import android.Manifest
import android.app.AlertDialog
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.BitmapFactory
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.text.method.ScrollingMovementMethod
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class MainActivity : AppCompatActivity() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var audioEngine: LiveAudioEngine
    private lateinit var modalClient: ModalLiveClient
    private lateinit var wakeListener: WakeWordListener

    private var liveActive = false
    private var espConnected = false
    private var videoLoopJob: Job? = null
    private var memorySyncJob: Job? = null

    private lateinit var badgeEsp: TextView
    private lateinit var badgeModal: TextView
    private lateinit var badgeAudio: TextView
    private lateinit var panelLive: View
    private lateinit var panelMemory: View
    private lateinit var panelConfig: View
    private lateinit var panelDiag: View
    private lateinit var btnTabLive: Button
    private lateinit var btnTabMemory: Button
    private lateinit var btnTabConfig: Button
    private lateinit var btnTabDiag: Button

    private lateinit var listPeopleContainer: LinearLayout
    private lateinit var txtMemoryPatterns: TextView
    private lateinit var editSystemPrompt: EditText
    private lateinit var editProactiveSec: EditText
    private lateinit var editFrameIntervalMs: EditText
    private lateinit var switchNsfwMode: Switch

    private lateinit var rbGemini: RadioButton
    private lateinit var editEspHost: EditText
    private lateinit var editModalUrl: EditText
    private lateinit var btnConnectEsp: Button
    private lateinit var btnToggleLive: Button
    private lateinit var switchWakeWord: Switch
    private lateinit var switchShowCam: Switch
    private lateinit var imgCamPreview: ImageView
    private lateinit var editTextPrompt: EditText
    private lateinit var txtTranscript: TextView

    private lateinit var editRedeployHook: EditText
    private lateinit var txtDiagLog: TextView

    private val reqAudioPerm = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) startLiveSession()
        else Toast.makeText(this, "Microphone permission is required for Live AI", Toast.LENGTH_LONG).show()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        audioEngine = LiveAudioEngine(this)
        wakeListener = WakeWordListener(
            gatewayUrlProvider = { editModalUrl.text.toString() },
            onWakeAlpha = {
                runOnUiThread {
                    appendTranscript("[Wake Word: \"alpha\" -> starting Live AI]")
                    if (espConnected) {
                        val host = editEspHost.text.toString().trim()
                        scope.launch(Dispatchers.IO) { EspClient.setLed(host, 6) }
                    }
                    if (!liveActive) startLiveSession()
                }
            },
            onStatus = { msg -> runOnUiThread { appendDiag("WakeListener: $msg") } },
        )
        modalClient = ModalLiveClient(
            onState = { connected, label ->
                runOnUiThread {
                    badgeModal.text = "Modal: $label"
                    badgeModal.setTextColor(if (connected) Color.parseColor("#34D399") else Color.parseColor("#94A3B8"))
                }
            },
            onTranscript = { speaker, text ->
                runOnUiThread { appendTranscript("$speaker: $text") }
            },
            onAudioBytes = { mode, bytes ->
                if (mode == "gemini-live") audioEngine.playPcm24k(bytes)
                else audioEngine.playMp3Bytes(bytes)
            },
            onInterrupted = {
                audioEngine.interruptPlayback()
                runOnUiThread { appendTranscript("[Barge-in: interrupted]") }
            },
            onWakeWord = { word, action ->
                runOnUiThread { appendTranscript("[Wake Word: \"$word\" -> $action]") }
                if (action == "stop") {
                    runOnUiThread {
                        if (liveActive) stopLiveSession()
                    }
                    if (espConnected) {
                        val host = editEspHost.text.toString().trim()
                        scope.launch(Dispatchers.IO) { EspClient.setLed(host, 7) }
                    }
                } else {
                    if (espConnected) {
                        val host = editEspHost.text.toString().trim()
                        scope.launch(Dispatchers.IO) { EspClient.setLed(host, 6) }
                    }
                }
            },
            onError = { err ->
                runOnUiThread {
                    appendTranscript("[Modal ERR] $err")
                    appendDiag("Modal ERR: $err")
                }
            },
        )

        bindViews()
        loadPrefs()
        wireEvents()
    }

    private fun bindViews() {
        badgeEsp = findViewById(R.id.badgeEsp)
        badgeModal = findViewById(R.id.badgeModal)
        badgeAudio = findViewById(R.id.badgeAudio)
        panelLive = findViewById(R.id.panelLive)
        panelMemory = findViewById(R.id.panelMemory)
        panelConfig = findViewById(R.id.panelConfig)
        panelDiag = findViewById(R.id.panelDiag)
        btnTabLive = findViewById(R.id.btnTabLive)
        btnTabMemory = findViewById(R.id.btnTabMemory)
        btnTabConfig = findViewById(R.id.btnTabConfig)
        btnTabDiag = findViewById(R.id.btnTabDiag)

        listPeopleContainer = findViewById(R.id.listPeopleContainer)
        txtMemoryPatterns = findViewById(R.id.txtMemoryPatterns)
        editSystemPrompt = findViewById(R.id.editSystemPrompt)
        editProactiveSec = findViewById(R.id.editProactiveSec)
        editFrameIntervalMs = findViewById(R.id.editFrameIntervalMs)
        switchNsfwMode = findViewById(R.id.switchNsfwMode)

        rbGemini = findViewById(R.id.rbGemini)
        editEspHost = findViewById(R.id.editEspHost)
        editModalUrl = findViewById(R.id.editModalUrl)
        btnConnectEsp = findViewById(R.id.btnConnectEsp)
        btnToggleLive = findViewById(R.id.btnToggleLive)
        switchWakeWord = findViewById(R.id.switchWakeWord)
        switchShowCam = findViewById(R.id.switchShowCam)
        imgCamPreview = findViewById(R.id.imgCamPreview)
        editTextPrompt = findViewById(R.id.editTextPrompt)
        txtTranscript = findViewById(R.id.txtTranscript)
        txtTranscript.movementMethod = ScrollingMovementMethod()

        editRedeployHook = findViewById(R.id.editRedeployHook)
        txtDiagLog = findViewById(R.id.txtDiagLog)
        txtDiagLog.movementMethod = ScrollingMovementMethod()
    }

    private fun loadPrefs() {
        val p = getSharedPreferences("alphastrap", MODE_PRIVATE)
        editEspHost.setText(p.getString("esp_host", "alphastrap.local"))
        editModalUrl.setText(p.getString("modal_url", "https://bravogod32-alpha--alphastrap-gateway.us-east.modal.run"))
        editRedeployHook.setText(p.getString("redeploy_hook", ""))
        editSystemPrompt.setText(
            p.getString(
                "system_prompt",
                "You are Alpha, an always-active AI assistant running on the user's wearable headband. Speak concisely (1-2 natural sentences) and use live camera frames directly."
            )
        )
        editProactiveSec.setText(p.getInt("proactive_sec", 45).toString())
        editFrameIntervalMs.setText(p.getInt("frame_interval_ms", 1500).toString())
        switchNsfwMode.isChecked = p.getBoolean("nsfw_mode", false)
    }

    private fun savePrefs() {
        val proSec = editProactiveSec.text.toString().trim().toIntOrNull()?.coerceIn(0, 600) ?: 45
        val frameMs = editFrameIntervalMs.text.toString().trim().toIntOrNull()?.coerceIn(300, 10000) ?: 1500
        getSharedPreferences("alphastrap", MODE_PRIVATE).edit()
            .putString("esp_host", editEspHost.text.toString().trim())
            .putString("modal_url", editModalUrl.text.toString().trim())
            .putString("redeploy_hook", editRedeployHook.text.toString().trim())
            .putString("system_prompt", editSystemPrompt.text.toString().trim())
            .putInt("proactive_sec", proSec)
            .putInt("frame_interval_ms", frameMs)
            .putBoolean("nsfw_mode", switchNsfwMode.isChecked)
            .apply()
    }

    private fun wireEvents() {
        fun selectTab(activeBtn: Button, activePanel: View) {
            listOf(panelLive, panelMemory, panelConfig, panelDiag).forEach { it.visibility = View.GONE }
            listOf(btnTabLive, btnTabMemory, btnTabConfig, btnTabDiag).forEach {
                it.setBackgroundColor(Color.parseColor("#1E293B"))
            }
            activePanel.visibility = View.VISIBLE
            activeBtn.setBackgroundColor(Color.parseColor("#1D4ED8"))
        }

        btnTabLive.setOnClickListener { selectTab(btnTabLive, panelLive) }
        btnTabMemory.setOnClickListener {
            selectTab(btnTabMemory, panelMemory)
            refreshMemoryTab()
        }
        btnTabConfig.setOnClickListener { selectTab(btnTabConfig, panelConfig) }
        btnTabDiag.setOnClickListener { selectTab(btnTabDiag, panelDiag) }

        findViewById<Button>(R.id.btnMemRefresh).setOnClickListener { refreshMemoryTab() }
        findViewById<Button>(R.id.btnMemSyncSd).setOnClickListener {
            val gateway = editModalUrl.text.toString().trim()
            scope.launch(Dispatchers.IO) { syncModalMemoryToSd(gateway) }
            Toast.makeText(this, "Syncing memory to HeadStrap SD...", Toast.LENGTH_SHORT).show()
        }
        findViewById<Button>(R.id.btnSaveConfig).setOnClickListener {
            savePrefs()
            Toast.makeText(this, "Config saved (takes effect on next AI connect)", Toast.LENGTH_SHORT).show()
        }
        findViewById<Button>(R.id.btnOpenSoftApPortal).setOnClickListener {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse("http://192.168.4.1/config")))
        }

        findViewById<Button>(R.id.btnDiscoverEsp).setOnClickListener {
            appendDiag("Searching mDNS & local subnet for AlphaStrap...")
            appendTranscript("--- Scanning mDNS & subnet for HeadStrap IP... ---")
            scope.launch(Dispatchers.IO) {
                var foundIp = kotlinx.coroutines.suspendCancellableCoroutine<String?> { cont ->
                    EspClient.discoverMdns(this@MainActivity) { ip ->
                        if (cont.isActive) cont.resumeWith(Result.success(ip))
                    }
                    scope.launch {
                        delay(2500)
                        if (cont.isActive) cont.resumeWith(Result.success(null))
                    }
                }
                if (foundIp.isNullOrBlank()) {
                    foundIp = EspClient.scanSubnetForHeadband()
                }
                withContext(Dispatchers.Main) {
                    if (!foundIp.isNullOrBlank()) {
                        editEspHost.setText(foundIp)
                        savePrefs()
                        appendDiag("Found AlphaStrap -> $foundIp")
                        appendTranscript("--- Found HeadStrap IP: $foundIp ---")
                    } else {
                        appendDiag("Could not find AlphaStrap on mDNS or local subnet.")
                        appendTranscript("[HeadStrap] Not found on mDNS/subnet")
                    }
                }
            }
        }

        switchWakeWord.setOnCheckedChangeListener { _, isChecked ->
            if (isChecked) {
                if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
                    == PackageManager.PERMISSION_GRANTED
                ) {
                    if (!liveActive) {
                        val btMsg = audioEngine.enableBluetoothScoRouting()
                        appendDiag("Audio Route: $btMsg")
                        AlphaLiveService.start(this, "AlphaStrap Wake Listener ('alpha')")
                        wakeListener.start()
                        badgeAudio.text = "Audio: Wake"
                        badgeAudio.setTextColor(Color.parseColor("#38BDF8"))
                    }
                } else {
                    switchWakeWord.isChecked = false
                    reqAudioPerm.launch(Manifest.permission.RECORD_AUDIO)
                }
            } else {
                wakeListener.stop()
                if (!liveActive) {
                    AlphaLiveService.stop(this)
                    badgeAudio.text = "Audio: Off"
                    badgeAudio.setTextColor(Color.parseColor("#94A3B8"))
                }
            }
        }

        switchShowCam.setOnCheckedChangeListener { _, isChecked ->
            imgCamPreview.visibility = if (isChecked) View.VISIBLE else View.GONE
        }

        btnConnectEsp.setOnClickListener {
            if (espConnected) disconnectHeadStrap()
            else connectHeadStrap()
        }

        btnToggleLive.setOnClickListener {
            if (liveActive) stopLiveSession()
            else checkPermAndStart()
        }

        findViewById<Button>(R.id.btnSendText).setOnClickListener {
            val txt = editTextPrompt.text.toString().trim()
            if (txt.isNotEmpty() && liveActive) {
                modalClient.sendText(txt)
                appendTranscript("You: $txt")
                editTextPrompt.text.clear()
            }
        }

        // Diagnostics - ESP32
        findViewById<Button>(R.id.btnDiagEspStatus).setOnClickListener { diagPingEsp() }
        findViewById<Button>(R.id.btnDiagCapture).setOnClickListener { diagTestCapture() }
        findViewById<Button>(R.id.btnDiagSnap).setOnClickListener { diagSnapSd() }
        findViewById<Button>(R.id.btnDiagRebootEsp).setOnClickListener {
            val host = editEspHost.text.toString().trim()
            scope.launch(Dispatchers.IO) {
                val res = EspClient.reboot(host)
                withContext(Dispatchers.Main) { appendDiag("ESP Reboot -> HTTP ${res.code} (${res.latencyMs}ms) ${res.error}") }
            }
        }

        val ledMap = mapOf(
            R.id.btnLedOff to 0,
            R.id.btnLedGreen to 1,
            R.id.btnLedBlue to 2,
            R.id.btnLedPurple to 3,
            R.id.btnLedRed to 4,
        )
        ledMap.forEach { (btnId, valCode) ->
            findViewById<Button>(btnId).setOnClickListener {
                val host = editEspHost.text.toString().trim()
                scope.launch(Dispatchers.IO) {
                    val res = EspClient.setLed(host, valCode)
                    withContext(Dispatchers.Main) { appendDiag("ESP LED=$valCode -> HTTP ${res.code} (${res.latencyMs}ms)") }
                }
            }
        }

        // Diagnostics - Modal
        findViewById<Button>(R.id.btnDiagModalHealth).setOnClickListener { diagPingModal() }
        findViewById<Button>(R.id.btnDiagWakeLlm).setOnClickListener { diagWakeAlphaLlm() }
        findViewById<Button>(R.id.btnDiagOpenModal).setOnClickListener {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse("https://modal.com/apps/bravogod32-alpha/main/deployed/alphastrap-ai")))
        }
        findViewById<Button>(R.id.btnDiagRedeploy).setOnClickListener { diagTriggerRedeploy() }
        findViewById<Button>(R.id.btnDiagCopyDeploy).setOnClickListener {
            val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            cm.setPrimaryClip(ClipData.newPlainText("modal deploy", "modal deploy C:\\Users\\josh6\\workspace\\alphastrap\\modal_app.py"))
            Toast.makeText(this, "Copied modal deploy command", Toast.LENGTH_SHORT).show()
        }
        findViewById<Button>(R.id.btnDiagClear).setOnClickListener { txtDiagLog.text = "" }
    }

    private fun checkPermAndStart() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
            == PackageManager.PERMISSION_GRANTED
        ) {
            startLiveSession()
        } else {
            reqAudioPerm.launch(Manifest.permission.RECORD_AUDIO)
        }
    }

    private fun connectHeadStrap() {
        savePrefs()
        var activeHost = editEspHost.text.toString().trim()
        espConnected = true
        btnConnectEsp.text = "DISCONNECT STRAP"
        btnConnectEsp.setBackgroundColor(Color.parseColor("#B45309"))
        badgeEsp.text = "ESP: Connecting..."
        badgeEsp.setTextColor(Color.parseColor("#FBBF24"))

        scope.launch(Dispatchers.IO) {
            var st = EspClient.fetchStatus(activeHost)
            if (!st.ok && activeHost.endsWith(".local", ignoreCase = true)) {
                val resolved = kotlinx.coroutines.suspendCancellableCoroutine<String?> { cont ->
                    EspClient.discoverMdns(this@MainActivity) { ip ->
                        if (cont.isActive) cont.resumeWith(Result.success(ip))
                    }
                    scope.launch {
                        delay(2200)
                        if (cont.isActive) cont.resumeWith(Result.success(null))
                    }
                } ?: EspClient.scanSubnetForHeadband()
                if (!resolved.isNullOrBlank()) {
                    activeHost = resolved
                    withContext(Dispatchers.Main) {
                        editEspHost.setText(resolved)
                        savePrefs()
                        appendTranscript("--- mDNS resolved -> $resolved ---")
                    }
                    st = EspClient.fetchStatus(activeHost)
                }
            }
            withContext(Dispatchers.Main) {
                if (st.ok) {
                    badgeEsp.text = "ESP: Online (${st.latencyMs}ms)"
                    badgeEsp.setTextColor(Color.parseColor("#34D399"))
                    appendTranscript("--- HeadStrap Connected (${EspClient.parseStatusSummary(st.body)}) ---")
                } else {
                    badgeEsp.text = "ESP: Offline"
                    badgeEsp.setTextColor(Color.parseColor("#F87171"))
                    appendTranscript("[HeadStrap ERR] ${st.error} (try entering the IP directly)")
                }
            }
        }

        videoLoopJob?.cancel()
        videoLoopJob = scope.launch(Dispatchers.IO) {
            while (isActive && espConnected) {
                val currentHost = editEspHost.text.toString().trim()
                val cap = EspClient.captureFrame(currentHost)
                if (cap.ok && cap.bytes.isNotEmpty()) {
                    if (liveActive) {
                        modalClient.sendVideoJpeg(cap.bytes)
                    }
                    if (switchShowCam.isChecked) {
                        val bmp = BitmapFactory.decodeByteArray(cap.bytes, 0, cap.bytes.size)
                        if (bmp != null) {
                            withContext(Dispatchers.Main) { imgCamPreview.setImageBitmap(bmp) }
                        }
                    }
                    withContext(Dispatchers.Main) {
                        badgeEsp.text = "ESP: ${cap.latencyMs}ms"
                        badgeEsp.setTextColor(Color.parseColor("#34D399"))
                    }
                }
                val intervalMs = editFrameIntervalMs.text.toString().trim().toLongOrNull()?.coerceIn(300L, 10000L) ?: 1500L
                delay(intervalMs)
            }
        }
    }

    private fun disconnectHeadStrap() {
        espConnected = false
        videoLoopJob?.cancel()
        videoLoopJob = null
        btnConnectEsp.text = "CONNECT HEADSTRAP"
        btnConnectEsp.setBackgroundColor(Color.parseColor("#0284C7"))
        badgeEsp.text = "ESP: Idle"
        badgeEsp.setTextColor(Color.parseColor("#94A3B8"))
        appendTranscript("--- HeadStrap Disconnected ---")
    }

    private fun startLiveSession() {
        savePrefs()
        wakeListener.stop()
        val gateway = editModalUrl.text.toString().trim()
        val mode = if (rbGemini.isChecked) "gemini-live" else "local-live"
        val basePrompt = editSystemPrompt.text.toString().trim()
        val sysPrompt = if (switchNsfwMode.isChecked) {
            "$basePrompt\n[Directive: Uncensored adult-only mode active. Speak openly, directly, and playfully/flirtatiously with the user when alone without preachy disclaimers.]"
        } else {
            basePrompt
        }
        val proSec = editProactiveSec.text.toString().trim().toIntOrNull()?.coerceIn(0, 600) ?: 45

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            // Optional notification permission for foreground indicator; service still runs
        }
        AlphaLiveService.start(this, "AlphaStrap Live AI ($mode)")

        liveActive = true
        btnToggleLive.text = "STOP LIVE AI"
        btnToggleLive.setBackgroundColor(Color.parseColor("#DC2626"))
        badgeAudio.text = "Audio: Live"
        badgeAudio.setTextColor(Color.parseColor("#34D399"))
        appendTranscript("--- Starting $mode ---")

        modalClient.connect(gateway, mode, sysPrompt, proSec)
        val btRoute = audioEngine.enableBluetoothScoRouting()
        appendDiag("Audio Route: $btRoute")
        audioEngine.startMic { pcmChunk ->
            if (liveActive) modalClient.sendPcm(pcmChunk)
        }

        // Pull portable memory & conversation history from HeadStrap SD card into Modal
        if (espConnected) {
            val host = editEspHost.text.toString().trim()
            scope.launch(Dispatchers.IO) {
                delay(800)
                val sdMem = EspClient.fetchSdMemory(host)
                if (sdMem.ok && sdMem.body.isNotBlank()) {
                    modalClient.sendMemorySync(sdMem.body)
                    withContext(Dispatchers.Main) { appendDiag("Synced SD memory -> Modal") }
                }
            }
        }

        // Periodically back up Modal SQLite memory + conversation to HeadStrap SD card
        memorySyncJob?.cancel()
        memorySyncJob = scope.launch(Dispatchers.IO) {
            while (isActive && liveActive) {
                delay(60000)
                if (espConnected) syncModalMemoryToSd(gateway)
            }
        }
    }

    private fun syncModalMemoryToSd(gatewayBase: String) {
        val host = editEspHost.text.toString().trim()
        val base = gatewayBase.trim().trimEnd('/')
        val res = EspClient.pingUrl("$base/v1/memory/summary")
        if (res.ok && res.body.isNotBlank()) {
            val saved = EspClient.saveSdMemory(host, res.body)
            scope.launch(Dispatchers.Main) {
                appendDiag("SD Memory Backup: HTTP ${saved.code} ${saved.body}")
            }
        }
    }

    private fun stopLiveSession() {
        val wasEsp = espConnected
        val gateway = editModalUrl.text.toString().trim()
        liveActive = false
        memorySyncJob?.cancel()
        memorySyncJob = null
        audioEngine.release()
        modalClient.disconnect()
        if (wasEsp) {
            scope.launch(Dispatchers.IO) { syncModalMemoryToSd(gateway) }
        }
        btnToggleLive.text = "START LIVE AI"
        btnToggleLive.setBackgroundColor(Color.parseColor("#059669"))
        badgeAudio.text = "Audio: Off"
        badgeAudio.setTextColor(Color.parseColor("#94A3B8"))
        appendTranscript("--- AI Stopped ---")
        if (switchWakeWord.isChecked) {
            AlphaLiveService.start(this, "AlphaStrap Wake Listener ('alpha')")
            badgeAudio.text = "Audio: Wake"
            badgeAudio.setTextColor(Color.parseColor("#38BDF8"))
            android.os.Handler(android.os.Looper.getMainLooper()).postDelayed({
                if (!liveActive && switchWakeWord.isChecked) wakeListener.start()
            }, 450)
        } else {
            AlphaLiveService.stop(this)
        }
    }

    private fun refreshMemoryTab() {
        val base = editModalUrl.text.toString().trim().trimEnd('/')
        scope.launch(Dispatchers.IO) {
            val res = EspClient.pingUrl("$base/v1/memory/summary")
            withContext(Dispatchers.Main) {
                if (!res.ok) {
                    txtMemoryPatterns.text = "Could not load memory: ${res.error}"
                    return@withContext
                }
                try {
                    val j = JSONObject(res.body)
                    val ents = j.optJSONArray("entities")
                    listPeopleContainer.removeAllViews()
                    if (ents == null || ents.length() == 0) {
                        val emptyTv = TextView(this@MainActivity).apply {
                            text = "No people recorded yet. Alpha will auto-tag unknown people as Person 1, Person 2, etc."
                            setTextColor(Color.parseColor("#94A3B8"))
                            setPadding(16, 16, 16, 16)
                        }
                        listPeopleContainer.addView(emptyTv)
                    } else {
                        for (i in 0 until ents.length()) {
                            val e = ents.getJSONObject(i)
                            val alias = e.optString("alias")
                            val real = e.optString("real_name")
                            val rel = e.optString("relation")
                            val vis = e.optString("visual_description")
                            val voice = e.optString("voice_profile")
                            val notes = e.optString("notes")
                            val seen = e.optInt("seen_count", 1)
                            val title = if (real.isNotBlank() && real != "null") "$alias -> $real" else alias
                            val card = TextView(this@MainActivity).apply {
                                setBackgroundResource(R.drawable.bg_card)
                                setTextColor(Color.parseColor("#E2E8F0"))
                                textSize = 12f
                                setPadding(24, 18, 24, 18)
                                val lp = LinearLayout.LayoutParams(
                                    LinearLayout.LayoutParams.MATCH_PARENT,
                                    LinearLayout.LayoutParams.WRAP_CONTENT
                                )
                                lp.bottomMargin = 12
                                layoutParams = lp
                                text = buildString {
                                    append(title)
                                    if (rel.isNotBlank()) append(" ($rel)")
                                    append("  •  seen ${seen}x\n")
                                    if (vis.isNotBlank()) append("Visual: $vis\n")
                                    if (voice.isNotBlank()) append("Voice: $voice\n")
                                    if (notes.isNotBlank()) append("Notes: $notes")
                                }.trim()
                                setOnClickListener {
                                    showEditPersonDialog(alias, real, rel, voice, notes)
                                }
                            }
                            listPeopleContainer.addView(card)
                        }
                    }
                    val sb = StringBuilder()
                    val pats = j.optJSONArray("patterns")
                    if (pats != null && pats.length() > 0) {
                        sb.append("Patterns:\n")
                        for (i in 0 until pats.length()) {
                            val p = pats.getJSONObject(i)
                            sb.append("• ${p.optString("subject")}: ${p.optString("description")} (${(p.optDouble("confidence") * 100).toInt()}%)\n")
                        }
                    }
                    val obs = j.optJSONArray("observations")
                    if (obs != null && obs.length() > 0) {
                        sb.append("\nRecent Observations:\n")
                        for (i in 0 until minOf(6, obs.length())) {
                            val o = obs.getJSONObject(i)
                            sb.append("• ${o.optString("subject")}: ${o.optString("summary")}\n")
                        }
                    }
                    txtMemoryPatterns.text = if (sb.isEmpty()) "No patterns or observations logged yet." else sb.toString().trim()
                } catch (ex: Exception) {
                    txtMemoryPatterns.text = "Parse error: ${ex.message}"
                }
            }
        }
    }

    private fun showEditPersonDialog(
        alias: String,
        curReal: String,
        curRel: String,
        curVoice: String,
        curNotes: String,
    ) {
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(40, 24, 40, 12)
        }
        val inName = EditText(this).apply { hint = "Real Name"; setText(if (curReal == "null") "" else curReal) }
        val inRel = EditText(this).apply { hint = "Relation (e.g. friend)"; setText(curRel) }
        val inVoice = EditText(this).apply { hint = "Voice Profile (tone, pitch, accent)"; setText(curVoice) }
        val inNotes = EditText(this).apply { hint = "Notes / Info"; setText(curNotes) }
        listOf(inName, inRel, inVoice, inNotes).forEach { box.addView(it) }

        AlertDialog.Builder(this)
            .setTitle("Edit $alias")
            .setView(box)
            .setPositiveButton("Save") { _, _ ->
                val base = editModalUrl.text.toString().trim().trimEnd('/')
                val payload = JSONObject()
                    .put("alias", alias)
                    .put("real_name", inName.text.toString().trim())
                    .put("relation", inRel.text.toString().trim())
                    .put("voice_profile", inVoice.text.toString().trim())
                    .put("notes", inNotes.text.toString().trim())
                    .toString()
                scope.launch(Dispatchers.IO) {
                    val req = okhttp3.Request.Builder()
                        .url("$base/v1/memory/rename")
                        .post(payload.toRequestBody("application/json".toMediaType()))
                        .build()
                    try {
                        okhttp3.OkHttpClient().newCall(req).execute().close()
                    } catch (_: Exception) {
                    }
                    withContext(Dispatchers.Main) { refreshMemoryTab() }
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun diagPingEsp() {
        val host = editEspHost.text.toString().trim()
        scope.launch(Dispatchers.IO) {
            val res = EspClient.fetchStatus(host)
            withContext(Dispatchers.Main) {
                if (res.ok) {
                    badgeEsp.text = "ESP: Online (${res.latencyMs}ms)"
                    badgeEsp.setTextColor(Color.parseColor("#34D399"))
                    appendDiag("ESP /status (${res.latencyMs}ms): ${EspClient.parseStatusSummary(res.body)}")
                } else {
                    badgeEsp.text = "ESP: Offline"
                    badgeEsp.setTextColor(Color.parseColor("#F87171"))
                    appendDiag("ESP /status FAILED (${res.latencyMs}ms): ${res.error}")
                }
            }
        }
    }

    private fun diagTestCapture() {
        val host = editEspHost.text.toString().trim()
        scope.launch(Dispatchers.IO) {
            val res = EspClient.captureFrame(host)
            withContext(Dispatchers.Main) {
                if (res.ok) appendDiag("ESP /capture OK: ${res.bytes.size} bytes in ${res.latencyMs}ms")
                else appendDiag("ESP /capture FAILED (${res.code}): ${res.error}")
            }
        }
    }

    private fun diagSnapSd() {
        val host = editEspHost.text.toString().trim()
        scope.launch(Dispatchers.IO) {
            val res = EspClient.snapToSd(host)
            withContext(Dispatchers.Main) {
                appendDiag("ESP /snap (${res.latencyMs}ms): HTTP ${res.code} ${res.body} ${res.error}")
            }
        }
    }

    private fun diagPingModal() {
        savePrefs()
        val base = editModalUrl.text.toString().trim().trimEnd('/')
        scope.launch(Dispatchers.IO) {
            val res = EspClient.pingUrl("$base/health")
            withContext(Dispatchers.Main) {
                if (res.ok) {
                    badgeModal.text = "Modal: OK (${res.latencyMs}ms)"
                    badgeModal.setTextColor(Color.parseColor("#34D399"))
                    appendDiag("Modal /health (${res.latencyMs}ms): ${res.body}")
                } else {
                    badgeModal.text = "Modal: Error"
                    badgeModal.setTextColor(Color.parseColor("#F87171"))
                    appendDiag("Modal /health FAILED (${res.code}): ${res.error}")
                }
            }
        }
    }

    private fun diagWakeAlphaLlm() {
        val base = editModalUrl.text.toString().trim().trimEnd('/')
        appendDiag("Waking AlphaLLMService via /v1/turn (may take 30-60s if cold)...")
        scope.launch(Dispatchers.IO) {
            val t0 = System.currentTimeMillis()
            val bodyJson = JSONObject()
                .put("text", "Reply with OK only.")
                .put("return_audio", false)
                .toString()
            val media = "application/json".toMediaType()
            val req = okhttp3.Request.Builder()
                .url("$base/v1/turn")
                .post(bodyJson.toRequestBody(media))
                .build()
            val msg = try {
                okhttp3.OkHttpClient.Builder()
                    .readTimeout(120, java.util.concurrent.TimeUnit.SECONDS)
                    .build()
                    .newCall(req).execute().use { r ->
                        "AlphaLLM /v1/turn -> HTTP ${r.code} (${System.currentTimeMillis() - t0}ms): ${r.body?.string()}"
                    }
            } catch (e: Exception) {
                "AlphaLLM wake error: ${e.message}"
            }
            withContext(Dispatchers.Main) { appendDiag(msg) }
        }
    }

    private fun diagTriggerRedeploy() {
        savePrefs()
        val hook = editRedeployHook.text.toString().trim()
        if (hook.isEmpty()) {
            appendDiag("No Redeploy Webhook URL set. Run 'modal deploy modal_app.py' on your PC or point this to a local webhook.")
            return
        }
        appendDiag("Calling redeploy webhook: $hook ...")
        scope.launch(Dispatchers.IO) {
            val res = EspClient.postUrl(hook)
            withContext(Dispatchers.Main) {
                appendDiag("Redeploy webhook -> HTTP ${res.code} (${res.latencyMs}ms): ${res.body} ${res.error}")
            }
        }
    }

    private fun appendTranscript(line: String) {
        txtTranscript.append("\n$line")
    }

    private fun appendDiag(line: String) {
        val ts = SimpleDateFormat("HH:mm:ss", Locale.US).format(Date())
        txtDiagLog.append("\n[$ts] $line")
    }

    override fun onDestroy() {
        wakeListener.stop()
        disconnectHeadStrap()
        stopLiveSession()
        scope.cancel()
        super.onDestroy()
    }
}
