package com.perryit.alphastrap

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.net.Inet4Address
import java.net.NetworkInterface
import java.util.concurrent.TimeUnit

data class EspResult(
    val ok: Boolean,
    val code: Int,
    val latencyMs: Long,
    val body: String = "",
    val bytes: ByteArray = ByteArray(0),
    val error: String = "",
)

object EspClient {

    private val http = OkHttpClient.Builder()
        .connectTimeout(3, TimeUnit.SECONDS)
        .readTimeout(5, TimeUnit.SECONDS)
        .writeTimeout(3, TimeUnit.SECONDS)
        .build()

    fun baseUrl(host: String, port: Int = 80): String {
        val clean = host.trim().removePrefix("http://").removePrefix("https://").trimEnd('/')
        return "http://$clean:$port"
    }

    fun fetchStatus(host: String): EspResult {
        val t0 = System.currentTimeMillis()
        return try {
            val req = Request.Builder().url("${baseUrl(host)}/status?client=android").build()
            http.newCall(req).execute().use { resp ->
                val ms = System.currentTimeMillis() - t0
                EspResult(resp.isSuccessful, resp.code, ms, body = resp.body?.string().orEmpty())
            }
        } catch (e: Exception) {
            EspResult(false, -1, System.currentTimeMillis() - t0, error = e.message ?: "Error")
        }
    }

    fun captureFrame(host: String): EspResult {
        val t0 = System.currentTimeMillis()
        return try {
            val req = Request.Builder().url("${baseUrl(host)}/capture").build()
            http.newCall(req).execute().use { resp ->
                val ms = System.currentTimeMillis() - t0
                val bytes = resp.body?.bytes() ?: ByteArray(0)
                EspResult(resp.isSuccessful && bytes.isNotEmpty(), resp.code, ms, bytes = bytes)
            }
        } catch (e: Exception) {
            EspResult(false, -1, System.currentTimeMillis() - t0, error = e.message ?: "Error")
        }
    }

    fun snapToSd(host: String): EspResult = simpleGet("${baseUrl(host)}/snap")

    fun setLed(host: String, presetVal: Int): EspResult =
        simpleGet("${baseUrl(host)}/control?var=led&val=$presetVal")

    fun reboot(host: String): EspResult = simpleGet("${baseUrl(host)}/reboot")

    fun fetchSdMemory(host: String): EspResult = simpleGet("${baseUrl(host)}/sd_memory")

    fun saveSdMemory(host: String, jsonStr: String): EspResult {
        val t0 = System.currentTimeMillis()
        return try {
            val media = "application/json".toMediaType()
            val req = Request.Builder()
                .url("${baseUrl(host)}/sd_save_memory")
                .post(jsonStr.toRequestBody(media))
                .build()
            http.newCall(req).execute().use { resp ->
                val ms = System.currentTimeMillis() - t0
                EspResult(resp.isSuccessful, resp.code, ms, body = resp.body?.string().orEmpty())
            }
        } catch (e: Exception) {
            EspResult(false, -1, System.currentTimeMillis() - t0, error = e.message ?: "Error")
        }
    }

    fun pingUrl(url: String): EspResult {
        val t0 = System.currentTimeMillis()
        return try {
            val req = Request.Builder().url(url).build()
            http.newCall(req).execute().use { resp ->
                val ms = System.currentTimeMillis() - t0
                EspResult(resp.isSuccessful, resp.code, ms, body = resp.body?.string().orEmpty())
            }
        } catch (e: Exception) {
            EspResult(false, -1, System.currentTimeMillis() - t0, error = e.message ?: "Error")
        }
    }

    fun postUrl(url: String): EspResult {
        val t0 = System.currentTimeMillis()
        return try {
            val emptyBody = okhttp3.RequestBody.create(null, ByteArray(0))
            val req = Request.Builder().url(url).post(emptyBody).build()
            http.newCall(req).execute().use { resp ->
                val ms = System.currentTimeMillis() - t0
                EspResult(resp.isSuccessful, resp.code, ms, body = resp.body?.string().orEmpty())
            }
        } catch (e: Exception) {
            EspResult(false, -1, System.currentTimeMillis() - t0, error = e.message ?: "Error")
        }
    }

    private fun simpleGet(url: String): EspResult {
        val t0 = System.currentTimeMillis()
        return try {
            val req = Request.Builder().url(url).build()
            http.newCall(req).execute().use { resp ->
                val ms = System.currentTimeMillis() - t0
                EspResult(resp.isSuccessful, resp.code, ms, body = resp.body?.string().orEmpty())
            }
        } catch (e: Exception) {
            EspResult(false, -1, System.currentTimeMillis() - t0, error = e.message ?: "Error")
        }
    }

    fun parseStatusSummary(jsonStr: String): String {
        return try {
            val j = JSONObject(jsonStr)
            val cam = if (j.optBoolean("camera_ready")) "OK (${j.optString("sensor")})" else "CAM ERROR"
            val wifi = if (j.optBoolean("wifi_connected")) "${j.optString("ssid")} (${j.optString("ip")}, ${j.optInt("rssi")}dBm)" else "Disconnected"
            val mode = if (j.optBoolean("modal_mode")) "MODAL" else "PC"
            "Cam: $cam | WiFi: $wifi | Mode: $mode | SD: ${j.optLong("sd_size_mb")}MB"
        } catch (_: Exception) {
            jsonStr
        }
    }

    fun discoverMdns(context: Context, onResult: (String?) -> Unit) {
        val nsd = context.getSystemService(Context.NSD_SERVICE) as? NsdManager
        if (nsd == null) {
            onResult(null)
            return
        }
        var done = false
        var discoveryListener: NsdManager.DiscoveryListener? = null
        val listener = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(regType: String) {}
            override fun onServiceFound(service: NsdServiceInfo) {
                if (done) return
                if (service.serviceName.contains("alphastrap", ignoreCase = true)) {
                    nsd.resolveService(service, object : NsdManager.ResolveListener {
                        override fun onResolveFailed(si: NsdServiceInfo, errorCode: Int) {}
                        override fun onServiceResolved(si: NsdServiceInfo) {
                            if (!done) {
                                done = true
                                try { discoveryListener?.let { nsd.stopServiceDiscovery(it) } } catch (_: Exception) {}
                                onResult(si.host?.hostAddress)
                            }
                        }
                    })
                }
            }
            override fun onServiceLost(service: NsdServiceInfo) {}
            override fun onDiscoveryStopped(serviceType: String) {}
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                if (!done) { done = true; onResult(null) }
            }
            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
        }
        discoveryListener = listener
        try {
            nsd.discoverServices("_http._tcp.", NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (_: Exception) {
            onResult(null)
        }
    }

    private fun localWifiPrefixes(): List<String> {
        val prefixes = LinkedHashSet<String>()
        try {
            val ifaces = NetworkInterface.getNetworkInterfaces() ?: return emptyList()
            for (iface in ifaces) {
                if (!iface.isUp || iface.isLoopback) continue
                val name = iface.name.lowercase()
                if (name.startsWith("rmnet") || name.startsWith("ccmni")) continue
                for (addr in iface.inetAddresses) {
                    if (addr is Inet4Address && !addr.isLoopbackAddress) {
                        val ip = addr.hostAddress ?: continue
                        val parts = ip.split(".")
                        if (parts.size == 4) {
                            prefixes.add("${parts[0]}.${parts[1]}.${parts[2]}")
                        }
                    }
                }
            }
        } catch (_: Exception) {
        }
        return prefixes.toList()
    }

    suspend fun scanSubnetForHeadband(): String? = coroutineScope {
        val prefixes = localWifiPrefixes()
        if (prefixes.isEmpty()) return@coroutineScope null
        val probeClient = OkHttpClient.Builder()
            .connectTimeout(320, TimeUnit.MILLISECONDS)
            .readTimeout(450, TimeUnit.MILLISECONDS)
            .build()
        for (prefix in prefixes) {
            val checks = (1..254).map { hostNum ->
                async(Dispatchers.IO) {
                    val candidate = "$prefix.$hostNum"
                    try {
                        val req = Request.Builder().url("http://$candidate:80/status").build()
                        probeClient.newCall(req).execute().use { resp ->
                            if (resp.isSuccessful && (resp.body?.string()?.contains("headband-esp32s3") == true)) {
                                candidate
                            } else null
                        }
                    } catch (_: Exception) {
                        null
                    }
                }
            }
            val found = checks.awaitAll().firstOrNull { it != null }
            if (found != null) return@coroutineScope found
        }
        null
    }
}
