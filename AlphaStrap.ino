/*
 * ============================================================================
 * HEADBAND VISUAL AI RIG — ESP32-S3-N16R8 CAM FIRMWARE (v2.2 COMPLETE)
 * ============================================================================
 * Target Board : ESP32-S3-WROOM-1 N16R8 CAM (Dual USB-C: OTG + CH340C TTL)
 * Camera       : OV3660 (3MP) / OV2640 (2MP) Hardware JPEG
 * Features     :
 *   - Dedicated MJPEG Video Stream on Port 81  -> http://<ip>:81/stream
 *   - Control, Capture, SD Snap & Status on 80 -> /status, /capture, /snap, /control, /wifi
 *   - 64GB FAT32 microSD (SD_MMC 1-bit on GPIO 38/39/40)
 *   - Static IP 192.168.2.64 on "Imagination Station" only (DHCP elsewhere)
 *   - mDNS Discovery -> http://alphastrap.local
 *   - WS2812 RGB LED (GPIO 48): 10% default, 30s fade-out, slow red Wi-Fi blink,
 *     and 100% white darkness auto fill light (pauses frame grab during live stream)
 *   - 2-Wire Trigger Button: GPIO 1 (INPUT_PULLUP) <-> GPIO 2 (OUTPUT LOW)
 * ============================================================================
 */

#include "esp_camera.h"
#include "esp_http_server.h"
#include <lwip/sockets.h>
#include <WiFi.h>
#include <DNSServer.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include "SD_MMC.h"

// -------- Default Config (Pre-filled from Blueprint Customizer) --------
#define DEFAULT_WIFI_SSID  "Imagination Station"
#define DEFAULT_WIFI_PASS  "masturbation"
#define MDNS_HOSTNAME      "alphastrap"
#define AP_FALLBACK_SSID   "AlphaStrap-Cam"
#define AP_FALLBACK_PASS   "alphastrap"
#define DEFAULT_MODAL_URL  "https://bravogod32-alpha--alphastrap-gateway.us-east.modal.run/health"
#define STARTUP_FRAMESIZE  FRAMESIZE_SVGA

// -------- Onboard Status LED & Trigger Button --------
#define RGB_LED_PIN        48
#define SWAP_LED_RG        true   // Set false if Green/Red appear normal on your board
#define LED_BRIGHTNESS_PCT 10     // Default brightness % for all normal status lights (1-100)
#define LED_FADE_MS        30000  // Fade out to blank after 30s unchanged
#define IDLE_STANDBY_MS    (30UL * 60UL * 1000UL) // Auto-standby after 30 min idle with no Wi-Fi
#define TRIGGER_BTN_PIN    1      // Adjacent pair: GPIO 1 (INPUT_PULLUP)
#define TRIGGER_GND_PIN    2      // Adjacent pair: GPIO 2 (OUTPUT LOW return)
#define STANDBY_BTN_PIN    42     // Standby/Power-off pair: GPIO 42 (INPUT_PULLUP) <-> GPIO 2 (LOW)

// -------- Onboard microSD Card (SD_MMC 1-bit Mode — 64GB FAT32) --------
#define SD_MMC_CMD         38
#define SD_MMC_CLK         39
#define SD_MMC_D0          40

// -------- ESP32-S3-N16R8 CAM Pin Definitions --------
#define PWDN_GPIO_NUM      -1
#define RESET_GPIO_NUM     -1
#define XCLK_GPIO_NUM      15
#define SIOD_GPIO_NUM      4
#define SIOC_GPIO_NUM      5
#define Y9_GPIO_NUM        16
#define Y8_GPIO_NUM        17
#define Y7_GPIO_NUM        18
#define Y6_GPIO_NUM        12
#define Y5_GPIO_NUM        10
#define Y4_GPIO_NUM        8
#define Y3_GPIO_NUM        9
#define Y2_GPIO_NUM        11
#define VSYNC_GPIO_NUM     6
#define HREF_GPIO_NUM      7
#define PCLK_GPIO_NUM      13

// -------- MJPEG Stream Constants --------
#define PART_BOUNDARY "123456789000000000000987654321"
static const char* STREAM_CONTENT_TYPE = "multipart/x-mixed-replace;boundary=" PART_BOUNDARY;
static const char* STREAM_BOUNDARY     = "\r\n--" PART_BOUNDARY "\r\n";
static const char* STREAM_PART         = "Content-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n";

// -------- Global Runtime State --------
Preferences    prefs;
httpd_handle_t control_httpd = NULL;
httpd_handle_t stream_httpd  = NULL;

// -------- Multi-Wi-Fi Priority & Smart Switching --------
#define MAX_WIFI_PROFILES         6
#define WIFI_ROAM_CHECK_MS        20000 // Non-blocking background scan interval when idle
#define WIFI_WEAK_RSSI_DEFAULT    -78   // Below this dBm, prefer a stronger lower-priority AP
#define WIFI_SWITCH_MARGIN_DEFAULT 12   // Required dB advantage to escape a weak AP

struct WifiProfile {
  String ssid;
  String pass;
  int    priority;
};

WifiProfile wifiProfiles[MAX_WIFI_PROFILES];
int      wifiProfileCount = 0;
int      currentPriority  = 1;
int      wifiWeakRssi     = WIFI_WEAK_RSSI_DEFAULT;
int      wifiSwitchMargin = WIFI_SWITCH_MARGIN_DEFAULT;
uint32_t lastRoamCheckMs  = 0;
bool     roamScanInProgress = false;
String   pendingRoamSSID  = "";
uint8_t  pendingRoamStreak = 0;
bool     apFallbackActive = false;
DNSServer dnsServer;

bool     cameraReady     = false;
bool     wifiConnected   = false;
bool     streamActive    = false;
bool     sdReady         = false;
uint64_t sdSizeMB        = 0;
uint32_t snapCount       = 0;
String   sensorModel     = "UNKNOWN";
String   currentSSID     = "";
String   currentPass     = "";
uint32_t triggerCount    = 0;
uint32_t lastBtnMs       = 0;
bool     btnHolding      = false;
bool     btnLongTriggered = false;
uint32_t btnDownMs       = 0;
bool     standbyHolding  = false;
bool     standbyLongTriggered = false;
uint32_t standbyDownMs   = 0;
uint32_t lastActivityMs  = 0;

// -------- Independent Modal Mode State --------
enum ModalState { MODAL_IDLE = 0, MODAL_PINGING = 1, MODAL_WAIT_APP = 2, MODAL_READY = 3 };
bool       modalMode     = false;
ModalState modalState    = MODAL_IDLE;
String     modalUrl      = "";
bool       appConnected  = false;

// -------- LED Effect State --------
uint8_t  curLedR         = 0;
uint8_t  curLedG         = 0;
uint8_t  curLedB         = 0;
uint32_t ledLastUpdateMs = 0;
bool     ledFadedOut     = false;
bool     wifiBlinkRed    = false;
bool     blinkOn         = false;
uint32_t lastBlinkMs     = 0;
uint32_t wakeBlinkUntilMs = 0;
uint8_t  wakeBlinkMode    = 0; // 0 = rapid blue (start), 1 = rapid red (stop)
uint32_t bootCount       = 0;

// -------- Low-Level LED Helper (Handles R/G Swap) --------
void writeRawLED(uint8_t r, uint8_t g, uint8_t b) {
  if (SWAP_LED_RG) {
    neopixelWrite(RGB_LED_PIN, g, r, b);
  } else {
    neopixelWrite(RGB_LED_PIN, r, g, b);
  }
}

void setStatusLED(uint8_t r, uint8_t g, uint8_t b) {
  float scale = (float)constrain(LED_BRIGHTNESS_PCT, 1, 100) / 100.0f;
  curLedR = (uint8_t)(r * scale);
  curLedG = (uint8_t)(g * scale);
  curLedB = (uint8_t)(b * scale);
  ledLastUpdateMs = millis();
  ledFadedOut = false;
  writeRawLED(curLedR, curLedG, curLedB);
}

void updateLedEffects() {
  if (wakeBlinkUntilMs > millis()) {
    // 2-second rapid fast blink: blue on "alpha alpha" (mode 0), red on "bravo bravo" (mode 1)
    if ((millis() - lastBlinkMs) >= 65) {
      lastBlinkMs = millis();
      blinkOn = !blinkOn;
      if (blinkOn) {
        if (wakeBlinkMode == 1) writeRawLED(255, 0, 0);
        else writeRawLED(0, 120, 255);
      } else {
        writeRawLED(0, 0, 0);
      }
    }
    return;
  } else if (wakeBlinkUntilMs > 0) {
    wakeBlinkUntilMs = 0;
    if (!cameraReady) setStatusLED(255, 0, 0);
    else if (!apFallbackActive && !(modalMode && modalState == MODAL_WAIT_APP)) {
      setStatusLED(0, wifiConnected ? 255 : 0, 0);
    }
  }

  if (apFallbackActive && cameraReady) {
    // Slow-loop (1s) fast double blue blink indicating SoftAP Config Mode
    uint32_t phase = millis() % 1000;
    bool on = (phase < 120) || (phase >= 240 && phase < 360);
    if (on != blinkOn) {
      blinkOn = on;
      if (on) {
        float scale = (float)constrain(LED_BRIGHTNESS_PCT, 1, 100) / 100.0f;
        writeRawLED(0, (uint8_t)(100 * scale), (uint8_t)(255 * scale));
      } else {
        writeRawLED(0, 0, 0);
      }
    }
    return;
  }

  if (wifiBlinkRed) {
    if ((millis() - lastBlinkMs) >= 1000) {
      lastBlinkMs = millis();
      blinkOn = !blinkOn;
      if (blinkOn) {
        uint8_t rr = (uint8_t)(255 * ((float)constrain(LED_BRIGHTNESS_PCT, 1, 100) / 100.0f));
        writeRawLED(rr, 0, 0);
      } else {
        writeRawLED(0, 0, 0);
      }
    }
    return;
  }

  if (modalMode && modalState == MODAL_WAIT_APP) {
    // Slow blinking yellow/orange while waiting for Android app connection
    if ((millis() - lastBlinkMs) >= 800) {
      lastBlinkMs = millis();
      blinkOn = !blinkOn;
      if (blinkOn) {
        float scale = (float)constrain(LED_BRIGHTNESS_PCT, 1, 100) / 100.0f;
        writeRawLED((uint8_t)(255 * scale), (uint8_t)(160 * scale), 0);
      } else {
        writeRawLED(0, 0, 0);
      }
    }
    return;
  }

  if (!ledFadedOut && cameraReady && (curLedR > 0 || curLedG > 0 || curLedB > 0)) {
    uint32_t elapsed = millis() - ledLastUpdateMs;
    if (elapsed >= LED_FADE_MS) {
      uint32_t fadeElapsed = elapsed - LED_FADE_MS;
      if (fadeElapsed >= 2000) {
        writeRawLED(0, 0, 0);
        ledFadedOut = true;
      } else {
        float scale = 1.0f - ((float)fadeElapsed / 2000.0f);
        writeRawLED((uint8_t)(curLedR * scale), (uint8_t)(curLedG * scale), (uint8_t)(curLedB * scale));
      }
    }
  }
}

// -------- Initialize OV3660 / OV2640 Camera --------
bool initCamera() {
  if (!psramFound()) {
    Serial.println("ERR:OPI PSRAM not detected! Set Tools->PSRAM->OPI PSRAM");
    return false;
  }

  camera_config_t config = {};
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer   = LEDC_TIMER_0;
  config.pin_d0       = Y2_GPIO_NUM;
  config.pin_d1       = Y3_GPIO_NUM;
  config.pin_d2       = Y4_GPIO_NUM;
  config.pin_d3       = Y5_GPIO_NUM;
  config.pin_d4       = Y6_GPIO_NUM;
  config.pin_d5       = Y7_GPIO_NUM;
  config.pin_d6       = Y8_GPIO_NUM;
  config.pin_d7       = Y9_GPIO_NUM;
  config.pin_xclk     = XCLK_GPIO_NUM;
  config.pin_pclk     = PCLK_GPIO_NUM;
  config.pin_vsync    = VSYNC_GPIO_NUM;
  config.pin_href     = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn     = PWDN_GPIO_NUM;
  config.pin_reset    = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.frame_size   = STARTUP_FRAMESIZE;
  config.pixel_format = PIXFORMAT_JPEG;
  config.grab_mode    = CAMERA_GRAB_LATEST;
  config.fb_location  = CAMERA_FB_IN_PSRAM;
  config.jpeg_quality = 15;
  config.fb_count     = 2;

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("WARN:Camera init failed (0x%x), retrying with fb_count=1 in PSRAM...\n", err);
    config.fb_count  = 1;
    config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
    err = esp_camera_init(&config);
  }
  if (err != ESP_OK) {
    Serial.printf("WARN:Camera PSRAM retry failed (0x%x), retrying QVGA in DRAM...\n", err);
    config.frame_size  = FRAMESIZE_QVGA;
    config.fb_location = CAMERA_FB_IN_DRAM;
    config.fb_count    = 1;
    config.grab_mode   = CAMERA_GRAB_WHEN_EMPTY;
    err = esp_camera_init(&config);
  }
  if (err != ESP_OK) {
    Serial.printf("ERR:Camera init failed (0x%x)\n", err);
    return false;
  }

  sensor_t* s = esp_camera_sensor_get();
  if (s != NULL) {
    if (s->id.PID == OV3660_PID) {
      sensorModel = "OV3660";
      s->set_vflip(s, 1);
      s->set_brightness(s, 1);
      s->set_saturation(s, -1);
    } else if (s->id.PID == OV2640_PID) {
      sensorModel = "OV2640";
    } else if (s->id.PID == OV5640_PID) {
      sensorModel = "OV5640";
    } else {
      sensorModel = "PID_0x" + String(s->id.PID, HEX);
    }
  }
  Serial.println("CAM_OK:" + sensorModel);
  return true;
}

// -------- Initialize Onboard microSD Card (1-bit SD_MMC, FAT32) --------
bool initSDCard() {
  SD_MMC.setPins(SD_MMC_CLK, SD_MMC_CMD, SD_MMC_D0);
  if (!SD_MMC.begin("/sdcard", true)) {
    Serial.println("SD_WARN:No FAT32 microSD detected (continuing stream-only)");
    sdReady = false;
    return false;
  }
  if (SD_MMC.cardType() == CARD_NONE) {
    Serial.println("SD_WARN:SD card type NONE");
    sdReady = false;
    return false;
  }
  sdSizeMB = SD_MMC.cardSize() / (1024 * 1024);
  if (!SD_MMC.exists("/snaps")) {
    SD_MMC.mkdir("/snaps");
  }
  sdReady = true;
  Serial.printf("SD_OK:%lluMB\n", sdSizeMB);
  return true;
}

String saveSnapshotToSD() {
  if (!sdReady || !cameraReady) return "";
  camera_fb_t* fb = esp_camera_fb_get();
  if (!fb) return "";

  snapCount++;
  String path = "/snaps/snap_" + String(bootCount) + "_" + String(snapCount) + ".jpg";
  File file = SD_MMC.open(path.c_str(), FILE_WRITE);
  if (file) {
    file.write(fb->buf, fb->len);
    file.close();
    Serial.println("SD_SAVED:" + path);
  } else {
    Serial.println("SD_ERR:Write failed for " + path);
    path = "";
  }
  esp_camera_fb_return(fb);
  return path;
}

// -------- Multi-Wi-Fi Profile Storage & Smart Roaming --------
void sortWifiProfiles() {
  for (int i = 0; i < wifiProfileCount - 1; i++) {
    for (int j = i + 1; j < wifiProfileCount; j++) {
      if (wifiProfiles[j].priority < wifiProfiles[i].priority) {
        WifiProfile tmp = wifiProfiles[i];
        wifiProfiles[i] = wifiProfiles[j];
        wifiProfiles[j] = tmp;
      }
    }
  }
}

void saveWifiProfiles() {
  sortWifiProfiles();
  prefs.begin("headband", false);
  prefs.putInt("wifi_cnt", wifiProfileCount);
  prefs.putInt("weak_rssi", wifiWeakRssi);
  prefs.putInt("sw_margin", wifiSwitchMargin);
  for (int i = 0; i < wifiProfileCount; i++) {
    prefs.putString(("w_ssid_" + String(i)).c_str(), wifiProfiles[i].ssid);
    prefs.putString(("w_pass_" + String(i)).c_str(), wifiProfiles[i].pass);
    prefs.putInt(("w_prio_" + String(i)).c_str(), wifiProfiles[i].priority);
  }
  if (wifiProfileCount > 0) {
    prefs.putString("ssid", wifiProfiles[0].ssid);
    prefs.putString("pass", wifiProfiles[0].pass);
  }
  prefs.end();
}

void clearAllWifiProfiles() {
  wifiProfileCount = 0;
  currentSSID = "";
  currentPass = "";
  prefs.begin("headband", false);
  prefs.putInt("wifi_cnt", 0);
  prefs.remove("ssid");
  prefs.remove("pass");
  for (int i = 0; i < MAX_WIFI_PROFILES; i++) {
    prefs.remove(("w_ssid_" + String(i)).c_str());
    prefs.remove(("w_pass_" + String(i)).c_str());
    prefs.remove(("w_prio_" + String(i)).c_str());
  }
  prefs.end();
  Serial.println("WIFI_CLEARED:All saved networks removed");
}

String urlDecode(const char* src);

void loadWifiProfiles() {
  prefs.begin("headband", false);
  bootCount = prefs.getUInt("boot_count", 0) + 1;
  prefs.putUInt("boot_count", bootCount);
  if (!prefs.getBool("wifi_wiped_v1", false)) {
    prefs.putBool("wifi_wiped_v1", true);
    prefs.putInt("wifi_cnt", 0);
    prefs.remove("ssid");
    prefs.remove("pass");
    for (int i = 0; i < MAX_WIFI_PROFILES; i++) {
      prefs.remove(("w_ssid_" + String(i)).c_str());
      prefs.remove(("w_pass_" + String(i)).c_str());
      prefs.remove(("w_prio_" + String(i)).c_str());
    }
  }
  modalMode = false; // Always boot in default PC/AlphaLive mode
  modalUrl = prefs.getString("modal_url", DEFAULT_MODAL_URL);
  wifiWeakRssi = prefs.getInt("weak_rssi", WIFI_WEAK_RSSI_DEFAULT);
  wifiSwitchMargin = prefs.getInt("sw_margin", WIFI_SWITCH_MARGIN_DEFAULT);
  int cnt = prefs.getInt("wifi_cnt", 0);
  if (cnt > MAX_WIFI_PROFILES) cnt = MAX_WIFI_PROFILES;

  wifiProfileCount = 0;
  bool migrated = false;
  for (int i = 0; i < cnt; i++) {
    String rawS = prefs.getString(("w_ssid_" + String(i)).c_str(), "");
    String rawP = prefs.getString(("w_pass_" + String(i)).c_str(), "");
    String s = urlDecode(rawS.c_str());
    String p = urlDecode(rawP.c_str());
    if (s.equalsIgnoreCase(DEFAULT_WIFI_SSID) && s != DEFAULT_WIFI_SSID) {
      s = DEFAULT_WIFI_SSID;
    }
    if (s != rawS || p != rawP) {
      migrated = true;
    }
    int prio = prefs.getInt(("w_prio_" + String(i)).c_str(), i + 1);
    if (s.length() > 0) {
      wifiProfiles[wifiProfileCount].ssid = s;
      wifiProfiles[wifiProfileCount].pass = p;
      wifiProfiles[wifiProfileCount].priority = prio;
      wifiProfileCount++;
    }
  }

  if (wifiProfileCount == 0 && !prefs.getBool("wifi_wiped_v1", false)) {
    String s = prefs.getString("ssid", DEFAULT_WIFI_SSID);
    String p = prefs.getString("pass", DEFAULT_WIFI_PASS);
    if (s.length() > 0 && s != "YOUR_WIFI_SSID") {
      wifiProfiles[0].ssid = s;
      wifiProfiles[0].pass = p;
      wifiProfiles[0].priority = 1;
      wifiProfileCount = 1;
    }
  }
  prefs.end();
  if (migrated) {
    saveWifiProfiles();
  }
  sortWifiProfiles();
}

void upsertWifiProfile(const String& ssid, const String& pass, int priority) {
  if (ssid.length() == 0) return;
  if (priority < 1) priority = 1;
  for (int i = 0; i < wifiProfileCount; i++) {
    if (wifiProfiles[i].ssid == ssid) {
      if (pass.length() > 0) wifiProfiles[i].pass = pass;
      wifiProfiles[i].priority = priority;
      saveWifiProfiles();
      return;
    }
  }
  if (wifiProfileCount < MAX_WIFI_PROFILES) {
    wifiProfiles[wifiProfileCount].ssid = ssid;
    wifiProfiles[wifiProfileCount].pass = pass;
    wifiProfiles[wifiProfileCount].priority = priority;
    wifiProfileCount++;
  } else {
    sortWifiProfiles();
    wifiProfiles[MAX_WIFI_PROFILES - 1].ssid = ssid;
    wifiProfiles[MAX_WIFI_PROFILES - 1].pass = pass;
    wifiProfiles[MAX_WIFI_PROFILES - 1].priority = priority;
  }
  saveWifiProfiles();
}

void deleteWifiProfile(const String& ssid) {
  for (int i = 0; i < wifiProfileCount; i++) {
    if (wifiProfiles[i].ssid == ssid) {
      for (int j = i; j < wifiProfileCount - 1; j++) {
        wifiProfiles[j] = wifiProfiles[j + 1];
      }
      wifiProfileCount--;
      saveWifiProfiles();
      return;
    }
  }
}

void blinkIpDigit(int d) {
  if (d == 0) {
    // Distinct amber pulse for digit '0' so you never have to count 10 blinks
    writeRawLED(255, 160, 0);
    delay(450);
    writeRawLED(0, 0, 0);
    delay(250);
    return;
  }
  for (int i = 0; i < d; i++) {
    writeRawLED(0, 160, 255);
    delay(220);
    writeRawLED(0, 0, 0);
    delay(220);
  }
}

void blinkIpOctet(uint8_t octet) {
  String s = String(octet);
  for (size_t i = 0; i < s.length(); i++) {
    blinkIpDigit(s[i] - '0');
    if (i + 1 < s.length()) {
      delay(1400); // Pause between digits of the same octet
    }
  }
}

void blinkIpLastTwoOctets() {
  IPAddress ip = WiFi.localIP();
  if (ip == IPAddress(0, 0, 0, 0) || ip == IPAddress(255, 255, 255, 255)) {
    Serial.printf("IP_BLINK_ERR:Invalid IP %s\n", ip.toString().c_str());
    for (int i = 0; i < 4; i++) {
      writeRawLED(255, 0, 0);
      delay(200);
      writeRawLED(0, 0, 0);
      delay(200);
    }
    setStatusLED(cameraReady ? 0 : 255, cameraReady ? 255 : 0, 0);
    return;
  }
  Serial.printf("IP_BLINK:%u.%u (from %s)\n", ip[2], ip[3], ip.toString().c_str());

  writeRawLED(0, 0, 0);
  delay(350);

  // 3rd octet (e.g., 2 in 192.168.2.64)
  blinkIpOctet(ip[2]);

  // Red separator indicating transition to final octet
  writeRawLED(255, 0, 0);
  delay(1500);
  writeRawLED(0, 0, 0);
  delay(400);

  // 4th octet (e.g., 64 -> 6 blinks, pause, 4 blinks)
  blinkIpOctet(ip[3]);

  // Ending red indicator before returning to normal status LED
  writeRawLED(255, 0, 0);
  delay(1500);
  setStatusLED(cameraReady ? 0 : 255, cameraReady ? 255 : 0, 0);
}

void startSoftAP() {
  WiFi.disconnect(false);
  delay(100);
  WiFi.mode(WIFI_AP_STA);
  WiFi.softAP(AP_FALLBACK_SSID, AP_FALLBACK_PASS);
  delay(100);
  dnsServer.start(53, "*", WiFi.softAPIP());
  apFallbackActive = true;
  wifiConnected = false;
  wifiBlinkRed = false;
  blinkOn = false;
  if (!cameraReady) setStatusLED(255, 0, 0);
  Serial.printf("AP_MODE:%s PASS:%s IP:%s\n",
                AP_FALLBACK_SSID, AP_FALLBACK_PASS, WiFi.softAPIP().toString().c_str());
  Serial.println("CONFIG_URL:http://" + WiFi.softAPIP().toString() + "/config");
}

void connectToProfile(int idx) {
  if (idx < 0 || idx >= wifiProfileCount) return;
  currentSSID = wifiProfiles[idx].ssid;
  currentPass = wifiProfiles[idx].pass;
  currentPriority = wifiProfiles[idx].priority;

  wifiConnected = false;
  apFallbackActive = false;
  dnsServer.stop();
  if (WiFi.status() == WL_CONNECTED) {
    WiFi.disconnect(false);
    delay(100);
  }

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.setSleep(false);
  WiFi.config((uint32_t)0, (uint32_t)0, (uint32_t)0); // Clean DHCP for all networks (avoids INADDR_NONE 255.255.255.255)

  Serial.printf("WIFI_CONNECTING:%s (prio=%d)\n", currentSSID.c_str(), currentPriority);
  if (cameraReady) setStatusLED(0, 100, 255);
  WiFi.begin(currentSSID.c_str(), currentPass.c_str());

  unsigned long start = millis();
  while ((millis() - start) < 15000) {
    if (WiFi.status() == WL_CONNECTED) {
      IPAddress ip = WiFi.localIP();
      if (ip != IPAddress(0, 0, 0, 0) && ip != IPAddress(255, 255, 255, 255)) {
        break;
      }
    }
    delay(400);
    Serial.print(".");
  }
  Serial.println();

  IPAddress finalIp = WiFi.localIP();
  if (WiFi.status() == WL_CONNECTED && finalIp != IPAddress(0, 0, 0, 0) && finalIp != IPAddress(255, 255, 255, 255)) {
    wifiConnected = true;
    wifiBlinkRed = false;
    apFallbackActive = false;
    setStatusLED(cameraReady ? 0 : 255, cameraReady ? 255 : 0, 0);
    MDNS.end();
    if (MDNS.begin(MDNS_HOSTNAME)) {
      MDNS.addService("http", "tcp", 80);
    }
    Serial.println("IP:" + WiFi.localIP().toString());
    Serial.println("STREAM_URL:http://" + WiFi.localIP().toString() + ":81/stream");
  } else {
    wifiBlinkRed = true;
    Serial.println("WIFI_FAIL:Could not connect");
  }
}

// -------- Connect Wi-Fi (Multi-AP Priority + Smart Signal Selection) --------
void connectWiFi(bool allowRestart) {
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);

  if (wifiProfileCount == 0) {
    Serial.println("WIFI_WAIT:No valid SSID saved. Hold trigger 10s for SoftAP or send WIFI:ssid|password");
    if (cameraReady) setStatusLED(0, 60, 200);
    return;
  }

  if (wifiProfileCount == 1) {
    connectToProfile(0);
    return;
  }

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  int n = WiFi.scanNetworks(false, false);

  int bestUsableIdx = -1;   // Highest priority (lowest number) with RSSI >= wifiWeakRssi
  int bestFallbackIdx = -1; // Strongest RSSI if all visible profiles are weak
  int bestFallbackRssi = -999;

  for (int p = 0; p < wifiProfileCount; p++) {
    int maxRssi = -999;
    for (int i = 0; i < n; i++) {
      if (WiFi.SSID(i) == wifiProfiles[p].ssid && WiFi.RSSI(i) > maxRssi) {
        maxRssi = WiFi.RSSI(i);
      }
    }
    if (maxRssi > -999) {
      if (maxRssi >= wifiWeakRssi && bestUsableIdx == -1) {
        bestUsableIdx = p; // Profiles are already sorted by priority ascending
      }
      if (maxRssi > bestFallbackRssi) {
        bestFallbackRssi = maxRssi;
        bestFallbackIdx = p;
      }
    }
  }
  WiFi.scanDelete();

  int chosen = (bestUsableIdx != -1) ? bestUsableIdx : ((bestFallbackIdx != -1) ? bestFallbackIdx : 0);
  connectToProfile(chosen);
}

void updateWifiRoaming() {
  if (apFallbackActive || wifiProfileCount <= 1 || streamActive) return;

  if (!roamScanInProgress) {
    if ((millis() - lastRoamCheckMs) >= WIFI_ROAM_CHECK_MS) {
      lastRoamCheckMs = millis();
      WiFi.scanNetworks(true, false);
      roamScanInProgress = true;
    }
    return;
  }

  int n = WiFi.scanComplete();
  if (n == WIFI_SCAN_RUNNING) return;
  roamScanInProgress = false;
  if (n < 0) {
    WiFi.scanDelete();
    return;
  }

  int profRssi[MAX_WIFI_PROFILES];
  for (int p = 0; p < wifiProfileCount; p++) {
    profRssi[p] = -999;
    for (int i = 0; i < n; i++) {
      if (WiFi.SSID(i) == wifiProfiles[p].ssid && WiFi.RSSI(i) > profRssi[p]) {
        profRssi[p] = WiFi.RSSI(i);
      }
    }
  }
  WiFi.scanDelete();

  int candidateIdx = -1;
  if (!wifiConnected) {
    int bestFallbackRssi = -999;
    for (int p = 0; p < wifiProfileCount; p++) {
      if (profRssi[p] > -999) {
        if (profRssi[p] >= wifiWeakRssi && candidateIdx == -1) {
          candidateIdx = p;
        } else if (candidateIdx == -1 && profRssi[p] > bestFallbackRssi) {
          bestFallbackRssi = profRssi[p];
          candidateIdx = p;
        }
      }
    }
    if (candidateIdx != -1) {
      pendingRoamSSID = "";
      pendingRoamStreak = 0;
      connectToProfile(candidateIdx);
    }
    return;
  }

  int curRssi = WiFi.RSSI();
  // 1. Upgrade to a higher-priority AP if it is comfortably usable (5 dB hysteresis)
  for (int p = 0; p < wifiProfileCount; p++) {
    if (wifiProfiles[p].ssid == currentSSID) break;
    if (profRssi[p] >= (wifiWeakRssi + 5)) {
      candidateIdx = p;
      break;
    }
  }

  // 2. If current AP is very weak, switch to a significantly stronger AP
  if (candidateIdx == -1 && curRssi < wifiWeakRssi) {
    int bestStrongRssi = curRssi + wifiSwitchMargin - 1;
    for (int p = 0; p < wifiProfileCount; p++) {
      if (wifiProfiles[p].ssid == currentSSID) continue;
      if (profRssi[p] > bestStrongRssi) {
        bestStrongRssi = profRssi[p];
        candidateIdx = p;
      }
    }
  }

  if (candidateIdx != -1 && wifiProfiles[candidateIdx].ssid != currentSSID) {
    if (pendingRoamSSID == wifiProfiles[candidateIdx].ssid) {
      pendingRoamStreak++;
    } else {
      pendingRoamSSID = wifiProfiles[candidateIdx].ssid;
      pendingRoamStreak = 1;
    }
    if (pendingRoamStreak >= 2) {
      Serial.printf("WIFI_ROAM:%s (%d dBm) -> %s (%d dBm)\n",
                    currentSSID.c_str(), curRssi,
                    wifiProfiles[candidateIdx].ssid.c_str(), profRssi[candidateIdx]);
      pendingRoamSSID = "";
      pendingRoamStreak = 0;
      connectToProfile(candidateIdx);
    }
  } else {
    pendingRoamSSID = "";
    pendingRoamStreak = 0;
  }
}

// -------- Build JSON Telemetry --------
String jsonEscape(const String& s) {
  String out;
  out.reserve(s.length() + 4);
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '\\' || c == '"') out += '\\';
    out += c;
  }
  return out;
}

String buildStatusJson() {
  sensor_t* s = cameraReady ? esp_camera_sensor_get() : NULL;
  String json = "{";
  json += "\"device\":\"headband-esp32s3\",";
  json += "\"hostname\":\"" + String(MDNS_HOSTNAME) + ".local\",";
  json += "\"wifi_connected\":" + String(wifiConnected ? "true" : "false") + ",";
  json += "\"ssid\":\"" + jsonEscape(currentSSID) + "\",";
  json += "\"ip\":\"" + (wifiConnected ? WiFi.localIP().toString() : "0.0.0.0") + "\",";
  json += "\"rssi\":" + String(wifiConnected ? WiFi.RSSI() : 0) + ",";
  json += "\"camera_ready\":" + String(cameraReady ? "true" : "false") + ",";
  json += "\"sensor\":\"" + jsonEscape(sensorModel) + "\",";
  json += "\"framesize\":" + String(s ? s->status.framesize : -1) + ",";
  json += "\"quality\":" + String(s ? s->status.quality : -1) + ",";
  json += "\"vflip\":" + String(s ? s->status.vflip : 0) + ",";
  json += "\"hmirror\":" + String(s ? s->status.hmirror : 0) + ",";
  json += "\"psram_free\":" + String(ESP.getFreePsram()) + ",";
  json += "\"heap_free\":" + String(ESP.getFreeHeap()) + ",";
  json += "\"sd_ready\":" + String(sdReady ? "true" : "false") + ",";
  json += "\"sd_size_mb\":" + String(sdSizeMB) + ",";
  json += "\"snap_count\":" + String(snapCount) + ",";
  json += "\"trigger_count\":" + String(triggerCount) + ",";
  json += "\"modal_mode\":" + String(modalMode ? "true" : "false") + ",";
  json += "\"modal_state\":" + String((int)modalState) + ",";
  json += "\"app_connected\":" + String(appConnected ? "true" : "false") + ",";
  json += "\"uptime_sec\":" + String(millis() / 1000);
  json += "}";
  return json;
}

void markAppConnected() {
  if (modalMode && !appConnected) {
    appConnected = true;
    modalState = MODAL_READY;
    if (cameraReady && wifiConnected && !apFallbackActive) {
      setStatusLED(0, 255, 0); // Green, then fades out after 30s timeout
    } else if (!cameraReady) {
      setStatusLED(255, 0, 0);
    }
    Serial.println("MODAL_APP_CONNECTED");
  }
}

void pingModalAndWaitApp() {
  if (!modalMode) return;
  modalState = MODAL_PINGING;
  appConnected = false;
  setStatusLED(255, 140, 0); // Orange/Yellow loading while pinging Modal endpoint

  if (modalUrl.length() > 0 && wifiConnected) {
    WiFiClientSecure client;
    client.setInsecure();
    HTTPClient http;
    http.setTimeout(5000);
    if (http.begin(client, modalUrl)) {
      int code = http.GET();
      Serial.printf("MODAL_PING:%s -> HTTP %d\n", modalUrl.c_str(), code);
      http.end();
    } else {
      Serial.println("MODAL_PING_ERR:HTTP begin failed");
    }
  } else {
    Serial.println("MODAL_WAIT:Waiting for Android app (no modal_url pinged)");
  }

  modalState = MODAL_WAIT_APP;
  blinkOn = false;
  lastBlinkMs = millis();
}

void toggleModalMode() {
  modalMode = !modalMode;

  if (modalMode) {
    Serial.println("MODE:MODAL_ON");
    // Slow 5 purple blinks indicating switch to Independent Modal Mode
    float scale = (float)constrain(LED_BRIGHTNESS_PCT, 1, 100) / 100.0f;
    uint8_t pr = (uint8_t)(180 * scale), pb = (uint8_t)(255 * scale);
    for (int i = 0; i < 5; i++) {
      writeRawLED(pr, 0, pb);
      delay(350);
      writeRawLED(0, 0, 0);
      delay(350);
    }
    // Show normal Wi-Fi check sequence: Blue (connecting) -> Green (connected) -> Yellow (Modal ping)
    setStatusLED(0, 100, 255);
    if (!wifiConnected || WiFi.status() != WL_CONNECTED) {
      connectWiFi(false);
    } else {
      delay(450);
    }
    if (wifiConnected && WiFi.status() == WL_CONNECTED) {
      setStatusLED(0, 255, 0);
      delay(700);
    } else {
      setStatusLED(255, 0, 0);
      delay(700);
    }
    pingModalAndWaitApp();
  } else {
    modalState = MODAL_IDLE;
    appConnected = false;
    Serial.println("MODE:PC_ALPHALIVE");
    for (int i = 0; i < 3; i++) {
      writeRawLED(0, 200, 120);
      delay(200);
      writeRawLED(0, 0, 0);
      delay(200);
    }
    if (!cameraReady) setStatusLED(255, 0, 0);
    else if (!apFallbackActive) setStatusLED(0, wifiConnected ? 255 : 0, 0);
  }
}

// -------- HTTP Handlers (Port 80 & Port 81) --------
static esp_err_t status_handler(httpd_req_t* req) {
  if (httpd_req_get_url_query_len(req) > 0) {
    char buf[64];
    if (httpd_req_get_url_query_str(req, buf, sizeof(buf)) == ESP_OK) {
      char cli[24];
      if (httpd_query_key_value(buf, "client", cli, sizeof(cli)) == ESP_OK && strcmp(cli, "android") == 0) {
        markAppConnected();
      }
    }
  }
  String json = buildStatusJson();
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  return httpd_resp_send(req, json.c_str(), json.length());
}

static esp_err_t capture_handler(httpd_req_t* req) {
  markAppConnected();
  if (!cameraReady) {
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }
  camera_fb_t* fb = esp_camera_fb_get();
  if (!fb) {
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  esp_err_t res = httpd_resp_send(req, (const char*)fb->buf, fb->len);
  esp_camera_fb_return(fb);
  return res;
}

static esp_err_t snap_sd_handler(httpd_req_t* req) {
  if (!sdReady) {
    httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "SD_NOT_READY");
    return ESP_FAIL;
  }
  String path = saveSnapshotToSD();
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  if (path.length() == 0) {
    httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "SD_SAVE_FAILED");
    return ESP_FAIL;
  }
  return httpd_resp_send(req, path.c_str(), path.length());
}

static esp_err_t control_handler(httpd_req_t* req) {
  char buf[128];
  size_t buf_len = httpd_req_get_url_query_len(req) + 1;
  if (buf_len > 1 && buf_len <= sizeof(buf)) {
    if (httpd_req_get_url_query_str(req, buf, buf_len) == ESP_OK) {
      char var[32], val[32];
      if (httpd_query_key_value(buf, "var", var, sizeof(var)) == ESP_OK &&
          httpd_query_key_value(buf, "val", val, sizeof(val)) == ESP_OK) {
        int v = atoi(val);
        sensor_t* s = cameraReady ? esp_camera_sensor_get() : NULL;
        bool handled = false;
        if (strcmp(var, "framesize") == 0 || strcmp(var, "quality") == 0 ||
            strcmp(var, "vflip") == 0 || strcmp(var, "hmirror") == 0) {
          if (!cameraReady || !s) {
            httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
            httpd_resp_send_500(req);
            return ESP_FAIL;
          }
          if (strcmp(var, "framesize") == 0) s->set_framesize(s, (framesize_t)v);
          else if (strcmp(var, "quality") == 0) s->set_quality(s, v);
          else if (strcmp(var, "vflip") == 0) s->set_vflip(s, v);
          else if (strcmp(var, "hmirror") == 0) s->set_hmirror(s, v);
          handled = true;
        } else if (strcmp(var, "led") == 0 && v >= 0 && v <= 7) {
          if (v == 6 || v == 7) {
            wakeBlinkMode = (v == 7) ? 1 : 0;
            wakeBlinkUntilMs = millis() + 2000;
            lastBlinkMs = 0;
            blinkOn = false;
          } else if (!cameraReady) {
            setStatusLED(255, 0, 0);
          } else {
            if (v == 0) setStatusLED(0, 0, 0);
            else if (v == 1) setStatusLED(0, 255, 0);
            else if (v == 2) setStatusLED(0, 100, 255);
            else if (v == 3) setStatusLED(200, 0, 255);
            else if (v == 4) setStatusLED(255, 0, 0);
            else if (v == 5) setStatusLED(255, 255, 255);
          }
          handled = true;
        }
        if (handled) {
          httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
          return httpd_resp_send(req, "OK", 2);
        }
      }
    }
  }
  httpd_resp_send_404(req);
  return ESP_FAIL;
}

String urlDecode(const char* src);

static esp_err_t wifi_handler(httpd_req_t* req) {
  char buf[384];
  size_t buf_len = httpd_req_get_url_query_len(req) + 1;
  if (buf_len > 1 && buf_len <= sizeof(buf)) {
    if (httpd_req_get_url_query_str(req, buf, buf_len) == ESP_OK) {
      char ssidBuf[128], passBuf[128], prioBuf[16];
      if (httpd_query_key_value(buf, "ssid", ssidBuf, sizeof(ssidBuf)) == ESP_OK &&
          httpd_query_key_value(buf, "pass", passBuf, sizeof(passBuf)) == ESP_OK) {
        int prio = 1;
        if (httpd_query_key_value(buf, "priority", prioBuf, sizeof(prioBuf)) == ESP_OK) {
          prio = atoi(prioBuf);
        }
        upsertWifiProfile(urlDecode(ssidBuf), urlDecode(passBuf), prio);
        httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
        httpd_resp_send(req, "WIFI_SAVED_REBOOTING", 20);
        delay(400);
        ESP.restart();
        return ESP_OK;
      }
    }
  }
  httpd_resp_send_404(req);
  return ESP_FAIL;
}

String buildWifiListJson() {
  String json = "{\"weak_rssi\":" + String(wifiWeakRssi) +
                ",\"switch_margin\":" + String(wifiSwitchMargin) +
                ",\"active_ssid\":\"" + jsonEscape(currentSSID) + "\",\"profiles\":[";
  for (int i = 0; i < wifiProfileCount; i++) {
    if (i > 0) json += ",";
    json += "{\"ssid\":\"" + jsonEscape(wifiProfiles[i].ssid) + "\",\"priority\":" + String(wifiProfiles[i].priority) + "}";
  }
  json += "]}";
  return json;
}

static esp_err_t wifi_list_handler(httpd_req_t* req) {
  String json = buildWifiListJson();
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  return httpd_resp_send(req, json.c_str(), json.length());
}

static esp_err_t wifi_add_handler(httpd_req_t* req) {
  char buf[384];
  size_t buf_len = httpd_req_get_url_query_len(req) + 1;
  if (buf_len > 1 && buf_len <= sizeof(buf)) {
    if (httpd_req_get_url_query_str(req, buf, buf_len) == ESP_OK) {
      char ssidBuf[128], passBuf[128] = "", prioBuf[16] = "1", rebBuf[8] = "0";
      if (httpd_query_key_value(buf, "ssid", ssidBuf, sizeof(ssidBuf)) == ESP_OK) {
        httpd_query_key_value(buf, "pass", passBuf, sizeof(passBuf));
        httpd_query_key_value(buf, "priority", prioBuf, sizeof(prioBuf));
        httpd_query_key_value(buf, "reboot", rebBuf, sizeof(rebBuf));
        upsertWifiProfile(urlDecode(ssidBuf), urlDecode(passBuf), atoi(prioBuf));
        String json = buildWifiListJson();
        httpd_resp_set_type(req, "application/json");
        httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
        httpd_resp_send(req, json.c_str(), json.length());
        if (atoi(rebBuf) == 1) {
          delay(400);
          ESP.restart();
        }
        return ESP_OK;
      }
    }
  }
  httpd_resp_send_404(req);
  return ESP_FAIL;
}

static esp_err_t wifi_del_handler(httpd_req_t* req) {
  char buf[192];
  size_t buf_len = httpd_req_get_url_query_len(req) + 1;
  if (buf_len > 1 && buf_len <= sizeof(buf)) {
    if (httpd_req_get_url_query_str(req, buf, buf_len) == ESP_OK) {
      char ssidBuf[128];
      if (httpd_query_key_value(buf, "ssid", ssidBuf, sizeof(ssidBuf)) == ESP_OK) {
        deleteWifiProfile(urlDecode(ssidBuf));
        String json = buildWifiListJson();
        httpd_resp_set_type(req, "application/json");
        httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
        return httpd_resp_send(req, json.c_str(), json.length());
      }
    }
  }
  httpd_resp_send_404(req);
  return ESP_FAIL;
}

static esp_err_t wifi_config_handler(httpd_req_t* req) {
  char buf[128];
  size_t buf_len = httpd_req_get_url_query_len(req) + 1;
  if (buf_len > 1 && buf_len <= sizeof(buf)) {
    if (httpd_req_get_url_query_str(req, buf, buf_len) == ESP_OK) {
      char weakBuf[16], margBuf[16];
      if (httpd_query_key_value(buf, "weak_rssi", weakBuf, sizeof(weakBuf)) == ESP_OK) {
        wifiWeakRssi = constrain(atoi(weakBuf), -95, -50);
      }
      if (httpd_query_key_value(buf, "margin", margBuf, sizeof(margBuf)) == ESP_OK) {
        wifiSwitchMargin = constrain(atoi(margBuf), 5, 35);
      }
      saveWifiProfiles();
      String json = buildWifiListJson();
      httpd_resp_set_type(req, "application/json");
      httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
      return httpd_resp_send(req, json.c_str(), json.length());
    }
  }
  httpd_resp_send_404(req);
  return ESP_FAIL;
}

static esp_err_t stream_handler(httpd_req_t* req) {
  markAppConnected();
  if (!cameraReady) return ESP_FAIL;
  if (apFallbackActive) {
    httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
    httpd_resp_set_status(req, "503 Service Unavailable");
    httpd_resp_send(req, "STREAM_DISABLED_IN_SOFTAP_MODE", 30);
    return ESP_FAIL;
  }
  if (streamActive) {
    httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
    httpd_resp_set_status(req, "503 Service Unavailable");
    httpd_resp_send(req, "STREAM_BUSY", 11);
    return ESP_FAIL;
  }
  camera_fb_t* fb = NULL;
  esp_err_t res = ESP_OK;
  char part_buf[64];

  streamActive = true;
  res = httpd_resp_set_type(req, STREAM_CONTENT_TYPE);
  if (res != ESP_OK) {
    streamActive = false;
    return res;
  }
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_set_hdr(req, "X-Framerate", "60");

  int sockfd = httpd_req_to_sockfd(req);
  int nodelay = 1;
  lwip_setsockopt(sockfd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));

  char hdr_buf[128];
  while (true) {
    fb = esp_camera_fb_get();
    if (!fb) {
      res = ESP_FAIL;
      break;
    }
    int hlen = snprintf(hdr_buf, sizeof(hdr_buf), "%sContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",
                        STREAM_BOUNDARY, (unsigned)fb->len);
    res = httpd_resp_send_chunk(req, hdr_buf, hlen);
    if (res == ESP_OK) {
      res = httpd_resp_send_chunk(req, (const char*)fb->buf, fb->len);
    }
    esp_camera_fb_return(fb);
    if (res != ESP_OK) break;
  }
  streamActive = false;
  return res;
}

String urlDecode(const char* src) {
  String out;
  while (*src) {
    if (*src == '%' && isxdigit((unsigned char)src[1]) && isxdigit((unsigned char)src[2])) {
      char hex[3] = { src[1], src[2], 0 };
      out += (char)strtol(hex, NULL, 16);
      src += 3;
    } else if (*src == '+') {
      out += ' ';
      src++;
    } else {
      out += *src++;
    }
  }
  return out;
}

static esp_err_t sd_list_handler(httpd_req_t* req) {
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  if (!sdReady) {
    httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "SD_NOT_READY");
    return ESP_FAIL;
  }
  String dirPath = "/snaps";
  char buf[160];
  size_t buf_len = httpd_req_get_url_query_len(req) + 1;
  if (buf_len > 1 && buf_len <= sizeof(buf)) {
    if (httpd_req_get_url_query_str(req, buf, buf_len) == ESP_OK) {
      char dirBuf[128];
      if (httpd_query_key_value(buf, "dir", dirBuf, sizeof(dirBuf)) == ESP_OK) {
        dirPath = urlDecode(dirBuf);
      }
    }
  }
  if (!dirPath.startsWith("/")) dirPath = "/" + dirPath;
  File root = SD_MMC.open(dirPath.c_str());
  if (!root || !root.isDirectory()) {
    if (root) root.close();
    httpd_resp_send_err(req, HTTPD_404_NOT_FOUND, "DIR_NOT_FOUND");
    return ESP_FAIL;
  }

  String json = "{\"sd_ready\":true,\"sd_size_mb\":" + String(sdSizeMB) +
                ",\"dir\":\"" + jsonEscape(dirPath) + "\",\"files\":[";
  bool first = true;
  File entry = root.openNextFile();
  while (entry) {
    String name = String(entry.name());
    int slash = name.lastIndexOf('/');
    String base = (slash >= 0) ? name.substring(slash + 1) : name;
    String fullPath = (dirPath == "/") ? ("/" + base) : (dirPath + "/" + base);
    if (!first) json += ",";
    first = false;
    json += "{\"name\":\"" + jsonEscape(base) + "\",\"path\":\"" + jsonEscape(fullPath) +
            "\",\"size\":" + String((uint32_t)entry.size()) +
            ",\"is_dir\":" + String(entry.isDirectory() ? "true" : "false") + "}";
    entry.close();
    entry = root.openNextFile();
  }
  root.close();
  json += "]}";
  httpd_resp_set_type(req, "application/json");
  return httpd_resp_send(req, json.c_str(), json.length());
}

static esp_err_t sd_file_handler(httpd_req_t* req) {
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  if (!sdReady) {
    httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "SD_NOT_READY");
    return ESP_FAIL;
  }
  char buf[192], pathBuf[160];
  size_t buf_len = httpd_req_get_url_query_len(req) + 1;
  if (buf_len <= 1 || buf_len > sizeof(buf) ||
      httpd_req_get_url_query_str(req, buf, buf_len) != ESP_OK ||
      httpd_query_key_value(buf, "path", pathBuf, sizeof(pathBuf)) != ESP_OK) {
    httpd_resp_send_404(req);
    return ESP_FAIL;
  }
  String fpath = urlDecode(pathBuf);
  if (!fpath.startsWith("/")) fpath = "/" + fpath;
  File f = SD_MMC.open(fpath.c_str(), FILE_READ);
  if (!f || f.isDirectory()) {
    if (f) f.close();
    httpd_resp_send_404(req);
    return ESP_FAIL;
  }

  String low = fpath;
  low.toLowerCase();
  if (low.endsWith(".jpg") || low.endsWith(".jpeg")) httpd_resp_set_type(req, "image/jpeg");
  else if (low.endsWith(".png")) httpd_resp_set_type(req, "image/png");
  else if (low.endsWith(".txt") || low.endsWith(".log") || low.endsWith(".json")) httpd_resp_set_type(req, "text/plain");
  else httpd_resp_set_type(req, "application/octet-stream");

  uint8_t chunk[2048];
  esp_err_t res = ESP_OK;
  while (f.available()) {
    size_t n = f.read(chunk, sizeof(chunk));
    if (n > 0) {
      res = httpd_resp_send_chunk(req, (const char*)chunk, n);
      if (res != ESP_OK) break;
    }
  }
  f.close();
  if (res == ESP_OK) {
    res = httpd_resp_send_chunk(req, NULL, 0);
  }
  return res;
}

static esp_err_t sd_del_handler(httpd_req_t* req) {
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  if (!sdReady) {
    httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "SD_NOT_READY");
    return ESP_FAIL;
  }
  char buf[192], pathBuf[160];
  size_t buf_len = httpd_req_get_url_query_len(req) + 1;
  if (buf_len <= 1 || buf_len > sizeof(buf) ||
      httpd_req_get_url_query_str(req, buf, buf_len) != ESP_OK ||
      httpd_query_key_value(buf, "path", pathBuf, sizeof(pathBuf)) != ESP_OK) {
    httpd_resp_send_404(req);
    return ESP_FAIL;
  }
  String fpath = urlDecode(pathBuf);
  if (!fpath.startsWith("/")) fpath = "/" + fpath;
  if (fpath == "/") {
    httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "CANNOT_DELETE_ROOT");
    return ESP_FAIL;
  }
  bool ok = SD_MMC.remove(fpath.c_str()) || SD_MMC.rmdir(fpath.c_str());
  String json = "{\"deleted\":" + String(ok ? "true" : "false") + ",\"path\":\"" + jsonEscape(fpath) + "\"}";
  httpd_resp_set_type(req, "application/json");
  return httpd_resp_send(req, json.c_str(), json.length());
}

static const char CONFIG_HTML[] PROGMEM = R"rawliteral(<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AlphaStrap Headband Config</title>
<style>
*{box-sizing:border-box}body{margin:0;padding:14px;background:#0a101b;color:#e2e8f0;font-family:system-ui,-apple-system,sans-serif}
h2{margin:0 0 10px;color:#38bdf8;font-size:18px}h3{margin:0 0 8px;color:#93c5fd;font-size:14px}
.card{background:#111a2b;border:1px solid #24344d;border-radius:10px;padding:12px;margin-bottom:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px}
input,select{background:#09101d;color:#f8fafc;border:1px solid #2c4160;border-radius:6px;padding:8px;font-size:14px}
input[type=text],input[type=password]{flex:1;min-width:140px}
button{background:#1d4ed8;color:#fff;border:none;border-radius:6px;padding:8px 12px;font-size:13px;font-weight:600;cursor:pointer}
button.sec{background:#1e293b;border:1px solid #334155}button.ok{background:#047857}button.del{background:#b91c1c}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:6px;border-bottom:1px solid #1e293b;text-align:left}
.scan-item{display:flex;justify-content:space-between;padding:7px 9px;margin:4px 0;background:#0c1524;border:1px solid #20314a;border-radius:6px;cursor:pointer}
.badge{padding:2px 6px;border-radius:4px;font-size:11px;background:#065f46;color:#6ee7b7}
.muted{color:#94a3b8;font-size:12px}
</style></head><body>
<h2>AlphaStrap On-the-Go Config</h2>
<div class="card"><div class="row">
<button onclick="loadStatus()">Refresh Status</button>
<button class="ok" onclick="snapSD()">Snap to SD</button>
<button class="del" onclick="rebootESP()">Reboot</button>
</div><div id="st" class="muted">Loading status...</div></div>

<div class="card"><h3>1. Scan & Add Wi-Fi Network</h3>
<div class="row"><button onclick="scanWifi()">Scan Nearby Wi-Fi</button><span id="scanMsg" class="muted"></span></div>
<div id="scanList"></div>
<div class="row" style="margin-top:8px">
<input id="ssid" type="text" placeholder="Wi-Fi SSID">
<input id="pass" type="password" placeholder="Password">
<input id="prio" type="number" value="1" min="1" max="6" style="width:70px" title="Priority (1=highest)">
</div>
<div class="row">
<button class="ok" onclick="saveWifi(false)">Save AP</button>
<button onclick="saveWifi(true)">Save & Connect (Reboot)</button>
</div></div>

<div class="card"><h3>2. Saved Wi-Fi Networks & Smart Switch</h3>
<table><thead><tr><th>Prio</th><th>SSID</th><th>State</th><th></th></tr></thead><tbody id="apTbl"></tbody></table>
<div class="row" style="margin-top:10px">
<span class="muted">Weak RSSI:</span><input id="weak" type="number" value="-78" min="-95" max="-50" style="width:75px">
<span class="muted">Margin dB:</span><input id="marg" type="number" value="12" min="5" max="35" style="width:70px">
<button class="sec" onclick="saveThresh()">Apply Thresholds</button>
</div></div>

<div class="card"><h3>3. Camera & LED Controls</h3>
<div class="row">
<select id="res" onchange="ctrl('framesize',this.value)">
<option value="5">QVGA (320x240)</option><option value="8">VGA (640x480)</option>
<option value="9" selected>SVGA (800x600)</option><option value="10">XGA (1024x768)</option><option value="11">HD (1280x720)</option>
</select>
<span class="muted">Quality:</span><input id="qual" type="number" value="15" min="8" max="40" style="width:65px">
<button class="sec" onclick="ctrl('quality',document.getElementById('qual').value)">Set Q</button>
</div>
<div class="row">
<button class="sec" onclick="ctrl('vflip',1)">V-Flip On</button><button class="sec" onclick="ctrl('vflip',0)">V-Flip Off</button>
<button class="sec" onclick="ctrl('hmirror',1)">H-Mirror On</button><button class="sec" onclick="ctrl('hmirror',0)">H-Mirror Off</button>
</div>
<div class="row">
<button class="sec" onclick="ctrl('led',0)">LED Off</button>
<button class="ok" onclick="ctrl('led',1)">Green</button>
<button onclick="ctrl('led',2)">Blue</button>
<button style="background:#7e22ce" onclick="ctrl('led',3)">Purple</button>
<button class="del" onclick="ctrl('led',4)">Red</button>
</div></div>

<div class="card"><h3>4. Device &amp; Connection Info</h3>
<div class="muted" style="line-height:1.55">
<b>SoftAP SSID:</b> AlphaStrap-Cam &nbsp;|&nbsp; <b>Password:</b> alphastrap<br>
<b>Portal URLs:</b> http://192.168.4.1/config &nbsp;or&nbsp; :81/config<br>
<b>mDNS Host:</b> alphastrap.local &nbsp;|&nbsp; <b>Stream:</b> :81/stream<br>
<b>GPIO 1+2 Short:</b> Snap to SD &nbsp;|&nbsp; <b>10s Hold:</b> SoftAP (no Wi-Fi) / IP Blink (connected)<br>
<b>GPIO 42+2 Short:</b> Deep Sleep Standby (RST wakes) &nbsp;|&nbsp; <b>10s Hold:</b> Modal Mode
</div>
<div class="row" style="margin-top:8px"><button class="del" onclick="clearAllWifi()">Clear All Saved Wi-Fi</button></div>
</div>

<script>
const API=location.protocol+'//'+location.hostname+':80';
async function loadStatus(){
  try{
    const r=await fetch(API+'/status');const d=await r.json();
    document.getElementById('st').textContent=`Cam: ${d.camera_ready?'OK ('+d.sensor+')':'ERR'} | WiFi: ${d.wifi_connected?d.ssid+' ('+d.ip+', '+d.rssi+'dBm)':'SoftAP 192.168.4.1'} | SD: ${d.sd_ready?d.sd_size_mb+'MB':'None'} | Up: ${d.uptime_sec}s`;
    if(d.framesize>=0)document.getElementById('res').value=d.framesize;
    if(d.quality>=0)document.getElementById('qual').value=d.quality;
  }catch(e){document.getElementById('st').textContent='Status error: '+e;}
}
async function loadSaved(){
  try{
    const r=await fetch(API+'/wifi_list');const d=await r.json();
    document.getElementById('weak').value=d.weak_rssi;document.getElementById('marg').value=d.switch_margin;
    const tb=document.getElementById('apTbl');tb.innerHTML='';
    (d.profiles||[]).forEach(p=>{
      const act=(p.ssid===d.active_ssid&&d.active_ssid)?'<span class="badge">ACTIVE</span>':'Standby';
      tb.innerHTML+=`<tr><td>${p.priority}</td><td>${p.ssid}</td><td>${act}</td><td><button class="del" onclick="delWifi('${encodeURIComponent(p.ssid)}')">Del</button></td></tr>`;
    });
  }catch(e){}
}
async function scanWifi(){
  document.getElementById('scanMsg').textContent='Scanning...';
  try{
    const r=await fetch(API+'/wifi_scan');const list=await r.json();
    const el=document.getElementById('scanList');el.innerHTML='';
    list.forEach(n=>{
      const div=document.createElement('div');div.className='scan-item';
      div.innerHTML=`<span>${n.ssid}</span><span class="muted">${n.rssi} dBm</span>`;
      div.onclick=()=>{document.getElementById('ssid').value=n.ssid;};
      el.appendChild(div);
    });
    document.getElementById('scanMsg').textContent=`Found ${list.length} networks (tap to select)`;
  }catch(e){document.getElementById('scanMsg').textContent='Scan failed: '+e;}
}
async function saveWifi(reb){
  const s=document.getElementById('ssid').value.trim(),p=document.getElementById('pass').value,pr=document.getElementById('prio').value||1;
  if(!s)return alert('Enter SSID');
  await fetch(`${API}/wifi_add?ssid=${encodeURIComponent(s)}&pass=${encodeURIComponent(p)}&priority=${pr}&reboot=${reb?1:0}`);
  if(reb){alert('Saved! Rebooting to connect...');}else{loadSaved();}
}
async function delWifi(encSsid){await fetch(`${API}/wifi_del?ssid=${encSsid}`);loadSaved();}
async function saveThresh(){
  const w=document.getElementById('weak').value,m=document.getElementById('marg').value;
  await fetch(`${API}/wifi_config?weak_rssi=${w}&margin=${m}`);loadSaved();
}
async function ctrl(v,val){await fetch(`${API}/control?var=${v}&val=${val}`);}
async function snapSD(){const r=await fetch(API+'/snap');alert('Saved: '+(await r.text()));}
async function clearAllWifi(){if(confirm('Clear ALL saved Wi-Fi networks?')){await fetch(API+'/wifi_clear');loadSaved();}}
async function rebootESP(){if(confirm('Reboot ESP32?')){fetch(API+'/reboot').catch(()=>{});}}
loadStatus();loadSaved();
</script></body></html>)rawliteral";

static esp_err_t config_portal_handler(httpd_req_t* req) {
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  if (!apFallbackActive) {
    httpd_resp_set_status(req, "403 Forbidden");
    httpd_resp_send(req, "CONFIG_ONLY_IN_SOFTAP_MODE", 26);
    return ESP_FAIL;
  }
  httpd_resp_set_type(req, "text/html");
  return httpd_resp_send(req, CONFIG_HTML, strlen(CONFIG_HTML));
}

static esp_err_t wifi_scan_handler(httpd_req_t* req) {
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  int n = WiFi.scanNetworks(false, false);
  String json = "[";
  bool first = true;
  for (int i = 0; i < n; i++) {
    String s = WiFi.SSID(i);
    if (s.length() == 0) continue;
    int rssi = WiFi.RSSI(i);
    bool dup = false;
    for (int j = 0; j < i; j++) {
      if (WiFi.SSID(j) == s && WiFi.RSSI(j) >= rssi) { dup = true; break; }
    }
    if (dup) continue;
    if (!first) json += ",";
    first = false;
    json += "{\"ssid\":\"" + jsonEscape(s) + "\",\"rssi\":" + String(rssi) + "}";
  }
  WiFi.scanDelete();
  json += "]";
  return httpd_resp_send(req, json.c_str(), json.length());
}

static esp_err_t captive_redirect_handler(httpd_req_t* req) {
  if (!apFallbackActive) {
    httpd_resp_send_404(req);
    return ESP_FAIL;
  }
  httpd_resp_set_status(req, "302 Found");
  httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/config");
  return httpd_resp_send(req, "", 0);
}

static esp_err_t wifi_clear_handler(httpd_req_t* req) {
  clearAllWifiProfiles();
  String json = buildWifiListJson();
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  return httpd_resp_send(req, json.c_str(), json.length());
}

static esp_err_t reboot_handler(httpd_req_t* req) {
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_send(req, "REBOOTING", 9);
  delay(300);
  ESP.restart();
  return ESP_OK;
}

static esp_err_t sd_save_memory_handler(httpd_req_t* req) {
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  if (!sdReady) {
    httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "SD_NOT_READY");
    return ESP_FAIL;
  }
  if (!SD_MMC.exists("/memory")) SD_MMC.mkdir("/memory");
  File f = SD_MMC.open("/memory/memory_export.json", FILE_WRITE);
  if (!f) {
    httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "SD_OPEN_FAILED");
    return ESP_FAIL;
  }
  char buf[1024];
  int remaining = req->content_len;
  size_t total = 0;
  while (remaining > 0) {
    int to_read = remaining > (int)sizeof(buf) ? (int)sizeof(buf) : remaining;
    int r = httpd_req_recv(req, buf, to_read);
    if (r <= 0) break;
    f.write((const uint8_t*)buf, r);
    remaining -= r;
    total += r;
  }
  f.close();
  String res = "{\"saved\":true,\"bytes\":" + String((unsigned)total) + "}";
  httpd_resp_set_type(req, "application/json");
  return httpd_resp_send(req, res.c_str(), res.length());
}

static esp_err_t sd_memory_handler(httpd_req_t* req) {
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  if (!sdReady || !SD_MMC.exists("/memory/memory_export.json")) {
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, "{\"entities\":[],\"patterns\":[],\"observations\":[],\"facts\":[]}", 59);
  }
  File f = SD_MMC.open("/memory/memory_export.json", FILE_READ);
  if (!f) {
    httpd_resp_send_404(req);
    return ESP_FAIL;
  }
  httpd_resp_set_type(req, "application/json");
  char chunk[1024];
  esp_err_t res = ESP_OK;
  while (f.available()) {
    size_t n = f.read((uint8_t*)chunk, sizeof(chunk));
    if (n > 0) {
      res = httpd_resp_send_chunk(req, chunk, n);
      if (res != ESP_OK) break;
    }
  }
  f.close();
  if (res == ESP_OK) res = httpd_resp_send_chunk(req, NULL, 0);
  return res;
}

void startServers() {
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.server_port = 80;
  config.max_uri_handlers = 24;
  config.lru_purge_enable = true;

  httpd_uri_t status_uri    = { "/status",      HTTP_GET, status_handler,        NULL };
  httpd_uri_t capture_uri   = { "/capture",     HTTP_GET, capture_handler,       NULL };
  httpd_uri_t control_uri   = { "/control",     HTTP_GET, control_handler,       NULL };
  httpd_uri_t wifi_uri      = { "/wifi",        HTTP_GET, wifi_handler,          NULL };
  httpd_uri_t wifi_list_uri = { "/wifi_list",   HTTP_GET, wifi_list_handler,     NULL };
  httpd_uri_t wifi_add_uri  = { "/wifi_add",    HTTP_GET, wifi_add_handler,      NULL };
  httpd_uri_t wifi_del_uri  = { "/wifi_del",    HTTP_GET, wifi_del_handler,      NULL };
  httpd_uri_t wifi_cfg_uri  = { "/wifi_config", HTTP_GET, wifi_config_handler,   NULL };
  httpd_uri_t wifi_scan_uri = { "/wifi_scan",   HTTP_GET, wifi_scan_handler,     NULL };
  httpd_uri_t snap_uri      = { "/snap",        HTTP_GET, snap_sd_handler,       NULL };
  httpd_uri_t sd_list_uri   = { "/sd_list",     HTTP_GET, sd_list_handler,       NULL };
  httpd_uri_t sd_file_uri   = { "/sd_file",     HTTP_GET, sd_file_handler,       NULL };
  httpd_uri_t sd_del_uri    = { "/sd_del",      HTTP_GET, sd_del_handler,        NULL };
  httpd_uri_t config_uri    = { "/config",      HTTP_GET, config_portal_handler, NULL };
  httpd_uri_t reboot_uri    = { "/reboot",      HTTP_GET, reboot_handler,        NULL };
  httpd_uri_t sd_mem_get    = { "/sd_memory",      HTTP_GET,  sd_memory_handler,      NULL };
  httpd_uri_t sd_mem_post   = { "/sd_save_memory", HTTP_POST, sd_save_memory_handler, NULL };
  httpd_uri_t wifi_clr_uri  = { "/wifi_clear",     HTTP_GET,  wifi_clear_handler,     NULL };
  httpd_uri_t cap_android   = { "/generate_204",   HTTP_GET,  captive_redirect_handler, NULL };
  httpd_uri_t cap_ios       = { "/hotspot-detect.html", HTTP_GET, captive_redirect_handler, NULL };
  httpd_uri_t cap_root      = { "/",               HTTP_GET,  captive_redirect_handler, NULL };

  if (httpd_start(&control_httpd, &config) == ESP_OK) {
    httpd_register_uri_handler(control_httpd, &status_uri);
    httpd_register_uri_handler(control_httpd, &capture_uri);
    httpd_register_uri_handler(control_httpd, &control_uri);
    httpd_register_uri_handler(control_httpd, &wifi_uri);
    httpd_register_uri_handler(control_httpd, &wifi_list_uri);
    httpd_register_uri_handler(control_httpd, &wifi_add_uri);
    httpd_register_uri_handler(control_httpd, &wifi_del_uri);
    httpd_register_uri_handler(control_httpd, &wifi_cfg_uri);
    httpd_register_uri_handler(control_httpd, &wifi_scan_uri);
    httpd_register_uri_handler(control_httpd, &snap_uri);
    httpd_register_uri_handler(control_httpd, &sd_list_uri);
    httpd_register_uri_handler(control_httpd, &sd_file_uri);
    httpd_register_uri_handler(control_httpd, &sd_del_uri);
    httpd_register_uri_handler(control_httpd, &config_uri);
    httpd_register_uri_handler(control_httpd, &reboot_uri);
    httpd_register_uri_handler(control_httpd, &sd_mem_get);
    httpd_register_uri_handler(control_httpd, &sd_mem_post);
    httpd_register_uri_handler(control_httpd, &wifi_clr_uri);
    httpd_register_uri_handler(control_httpd, &cap_android);
    httpd_register_uri_handler(control_httpd, &cap_ios);
    httpd_register_uri_handler(control_httpd, &cap_root);
  }

  config.server_port = 81;
  config.ctrl_port   = 32769;
  httpd_uri_t stream_uri    = { "/stream", HTTP_GET, stream_handler,        NULL };
  httpd_uri_t config81_uri  = { "/config", HTTP_GET, config_portal_handler, NULL };
  if (httpd_start(&stream_httpd, &config) == ESP_OK) {
    httpd_register_uri_handler(stream_httpd, &stream_uri);
    httpd_register_uri_handler(stream_httpd, &config81_uri);
  }
}

// -------- USB-TTL Serial Command Handler --------
void handleSerialCommands() {
  if (!Serial.available()) return;
  String line = Serial.readStringUntil('\n');
  line.trim();
  if (line.length() == 0) return;
  lastActivityMs = millis();

  if (line.startsWith("WIFI:")) {
    String payload = line.substring(5);
    int sep = payload.indexOf('|');
    if (sep > 0) {
      String s = payload.substring(0, sep);
      String rest = payload.substring(sep + 1);
      int sep2 = rest.indexOf('|');
      String p = (sep2 >= 0) ? rest.substring(0, sep2) : rest;
      int prio = (sep2 >= 0) ? rest.substring(sep2 + 1).toInt() : 1;
      upsertWifiProfile(s, p, prio);
      Serial.println("WIFI_SAVED:" + s);
      delay(300);
      ESP.restart(); // Clean reboot avoids hot-reconnect LoadStoreError
    } else {
      Serial.println("ERR:Use WIFI:ssid|password or WIFI:ssid|password|priority");
    }
  } else if (line == "WIFI_LIST") {
    Serial.println("WIFI_LIST:" + buildWifiListJson());
  } else if (line == "WIFI_CLEAR") {
    clearAllWifiProfiles();
  } else if (line.startsWith("WIFI_DEL:")) {
    deleteWifiProfile(line.substring(9));
    Serial.println("WIFI_LIST:" + buildWifiListJson());
  } else if (line == "STATUS") {
    Serial.println("STATUS:" + buildStatusJson());
  } else if (line == "SNAP") {
    String path = saveSnapshotToSD();
    if (path.length() == 0) Serial.println("SD_ERR:Snapshot failed or SD not ready");
  } else if (line.startsWith("LED:")) {
    int r = 0, g = 0, b = 0;
    sscanf(line.c_str() + 4, "%d,%d,%d", &r, &g, &b);
    setStatusLED(constrain(r, 0, 255), constrain(g, 0, 255), constrain(b, 0, 255));
    Serial.println("LED_OK");
  } else if (line == "AP_ON") {
    startSoftAP();
  } else if (line == "AP_OFF") {
    apFallbackActive = false;
    connectWiFi(true);
  } else if (line == "STANDBY") {
    enterStandbyDeepSleep();
  } else if (line == "MODAL_TOGGLE") {
    toggleModalMode();
  } else if (line.startsWith("MODAL_URL:")) {
    modalUrl = line.substring(10);
    prefs.begin("headband", false);
    prefs.putString("modal_url", modalUrl);
    prefs.end();
    Serial.println("MODAL_URL_SAVED:" + modalUrl);
  } else if (line == "REBOOT") {
    Serial.println("REBOOTING");
    delay(200);
    ESP.restart();
  } else {
    Serial.println("HELP:Commands -> WIFI:ssid|pass | STATUS | SNAP | LED:r,g,b | REBOOT");
  }
}

void enterStandbyDeepSleep() {
  Serial.println("STANDBY:Entering deep sleep (press RST to power back on)");
  Serial.flush();

  // Brief visual cue then turn status LED completely off
  writeRawLED(40, 0, 0);
  delay(250);
  writeRawLED(0, 0, 0);

  if (cameraReady) {
    esp_camera_deinit();
    cameraReady = false;
  }
  if (sdReady) {
    SD_MMC.end();
    sdReady = false;
  }
  WiFi.disconnect(true);
  WiFi.mode(WIFI_OFF);

  delay(50);
  esp_deep_sleep_start(); // No wake sources: press RST to wake
}

void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.println();
  Serial.println("=== HEADBAND ESP32-S3 AI CAM BOOT (v2.2) ===");

  setStatusLED(255, 180, 0); // Yellow = booting

  loadWifiProfiles();

  cameraReady = initCamera();
  if (!cameraReady) {
    setStatusLED(255, 0, 0); // Solid Red = Camera Init Error
  }

  pinMode(TRIGGER_GND_PIN, OUTPUT);
  digitalWrite(TRIGGER_GND_PIN, LOW);
  pinMode(TRIGGER_BTN_PIN, INPUT_PULLUP);
  pinMode(STANDBY_BTN_PIN, INPUT_PULLUP);

  initSDCard();
  connectWiFi(true);
  startServers();
  if (modalMode) {
    pingModalAndWaitApp();
  }
  lastActivityMs = millis();
  Serial.println("STATUS:" + buildStatusJson());
}

void loop() {
  if (apFallbackActive) {
    dnsServer.processNextRequest();
  }
  handleSerialCommands();

  // Standby / Mode-Switch button (GPIO 42 -> GPIO 2 LOW):
  //   - Short press: enter standby/deep-sleep (press RST to wake)
  //   - Hold 10 seconds: toggle Independent Modal Mode (5 slow purple blinks)
  bool sbLow = (digitalRead(STANDBY_BTN_PIN) == LOW);
  if (sbLow && !standbyHolding) {
    standbyHolding = true;
    standbyLongTriggered = false;
    standbyDownMs = millis();
  } else if (sbLow && standbyHolding) {
    if (!standbyLongTriggered && (millis() - standbyDownMs) >= 10000) {
      standbyLongTriggered = true;
      toggleModalMode();
    }
  } else if (!sbLow && standbyHolding) {
    standbyHolding = false;
    if (!standbyLongTriggered && (millis() - standbyDownMs) >= 50) {
      enterStandbyDeepSleep();
    }
  }

  // Headband physical trigger button (GPIO 1 -> GPIO 2):
  //   - Short press: save snapshot to SD
  //   - Hold 10 seconds: enter SoftAP Config Mode (192.168.4.1:81/config)
  bool btnLow = (digitalRead(TRIGGER_BTN_PIN) == LOW);
  if (btnLow && !btnHolding) {
    btnHolding = true;
    btnLongTriggered = false;
    btnDownMs = millis();
  } else if (btnLow && btnHolding) {
    if (!btnLongTriggered && (millis() - btnDownMs) >= 10000) {
      btnLongTriggered = true;
      if (!wifiConnected && WiFi.status() != WL_CONNECTED) {
        startSoftAP();
      } else {
        blinkIpLastTwoOctets();
      }
    }
  } else if (!btnLow && btnHolding) {
    btnHolding = false;
    if (!btnLongTriggered && (millis() - btnDownMs) >= 50 && (millis() - lastBtnMs) > 600) {
      lastBtnMs = millis();
      triggerCount++;
      Serial.printf("BTN_TRIGGER:%u\n", triggerCount);
      setStatusLED(200, 0, 255); // Purple flash
      if (sdReady && !streamActive) {
        saveSnapshotToSD();
      }
      delay(120);
      if (!cameraReady) {
        setStatusLED(255, 0, 0);
      } else if (!apFallbackActive) {
        setStatusLED(0, wifiConnected ? 255 : 0, 0);
      }
    }
  }

  if (!apFallbackActive) {
    if (wifiConnected && WiFi.status() != WL_CONNECTED) {
      wifiConnected = false;
      wifiBlinkRed = true;
    } else if (!wifiConnected && WiFi.status() == WL_CONNECTED) {
      wifiConnected = true;
      wifiBlinkRed = false;
      setStatusLED(cameraReady ? 0 : 255, cameraReady ? 255 : 0, 0);
    }
  }

  if (btnLow || sbLow) {
    lastActivityMs = millis();
  }

  if (wifiConnected || apFallbackActive || streamActive) {
    lastActivityMs = millis();
  } else if ((millis() - lastActivityMs) >= IDLE_STANDBY_MS) {
    Serial.println("IDLE_TIMEOUT:30m with no Wi-Fi or activity -> entering standby");
    enterStandbyDeepSleep();
  }

  updateWifiRoaming();
  updateLedEffects();
  delay(10);
}
