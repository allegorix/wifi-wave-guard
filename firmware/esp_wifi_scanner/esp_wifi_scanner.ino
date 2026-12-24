/*
 * ESP Wi-Fi AP & RSSI Telemetry Node (Standard Arduino WiFi.scanNetworks() API)
 *
 * Uses ONLY the standard ESP8266WiFi station + WiFi.scanNetworks() API
 * (no promiscuous mode, no raw frame sniffing).
 *
 * Connects to your 2.4 GHz Wi-Fi router (configured via the "ESP-Motion-Setup"
 * portal at http://192.168.4.1/ — reuses the same EEPROM config format as
 * esp_motion_sense) and sends live JSON UDP telemetry to your tablet/LAN:
 *   1. Periodic 2.4 GHz AP scan results: BSSID, SSID, Channel, Power (dBm), Encryption
 *   2. Fast (~20 Hz) connected-link RSSI updates for real-time RF wave monitoring
 */

#include <Arduino.h>
#include <EEPROM.h>
#include <ESP8266WebServer.h>
#include <ESP8266WiFi.h>
#include <WiFiUdp.h>

#define DEFAULT_WIFI_SSID   ""
#define DEFAULT_WIFI_PASS   ""
#define DEFAULT_TARGET_IP   "192.168.1.16"
#define DEFAULT_TARGET_PORT 9876
#define DEFAULT_NODE_NAME   "esp8266-1"

static const uint32_t CONFIG_MAGIC = 0x4D534E53; // Shared with esp_motion_sense
static const unsigned long RSSI_INTERVAL_MS = 50;   // 20 Hz link RSSI
static const unsigned long SCAN_INTERVAL_MS = 3500; // AP scan every 3.5s

struct SensorConfig {
  uint32_t magic;
  char ssid[40];
  char pass[64];
  char serverIp[40];
  uint16_t serverPort;
  char nodeName[24];
};

SensorConfig cfg;
WiFiUDP udp;
ESP8266WebServer setupServer(80);

bool apMode = false;
bool scanInFlight = false;
uint32_t seqNum = 0;
uint32_t scanId = 0;
unsigned long lastRssiMs = 0;
unsigned long lastScanMs = 0;

const char* encName(uint8_t enc) {
  switch (enc) {
    case ENC_TYPE_NONE: return "OPEN";
    case ENC_TYPE_WEP:  return "WEP";
    case ENC_TYPE_TKIP: return "WPA-PSK";
    case ENC_TYPE_CCMP: return "WPA2-PSK";
    case ENC_TYPE_AUTO: return "WPA/WPA2-PSK";
    default:            return "WPA2/OTHER";
  }
}

void jsonEscape(const String& in, char* out, size_t outCap) {
  size_t j = 0;
  for (size_t i = 0; i < in.length() && j + 2 < outCap; i++) {
    char c = in[i];
    if (c == '"' || c == '\\') {
      if (j + 3 >= outCap) break;
      out[j++] = '\\';
      out[j++] = c;
    } else if ((uint8_t)c >= 32 && (uint8_t)c < 127) {
      out[j++] = c;
    }
  }
  out[j] = '\0';
}

void loadConfig() {
  EEPROM.begin(sizeof(SensorConfig) + 16);
  EEPROM.get(0, cfg);
  if (cfg.magic != CONFIG_MAGIC) {
    memset(&cfg, 0, sizeof(cfg));
    cfg.magic = CONFIG_MAGIC;
    strncpy(cfg.ssid, DEFAULT_WIFI_SSID, sizeof(cfg.ssid) - 1);
    strncpy(cfg.pass, DEFAULT_WIFI_PASS, sizeof(cfg.pass) - 1);
    strncpy(cfg.serverIp, DEFAULT_TARGET_IP, sizeof(cfg.serverIp) - 1);
    cfg.serverPort = DEFAULT_TARGET_PORT;
    strncpy(cfg.nodeName, DEFAULT_NODE_NAME, sizeof(cfg.nodeName) - 1);
  }
  if (cfg.serverPort == 0) cfg.serverPort = DEFAULT_TARGET_PORT;
  if (cfg.nodeName[0] == '\0') strncpy(cfg.nodeName, DEFAULT_NODE_NAME, sizeof(cfg.nodeName) - 1);
}

void saveConfig() {
  cfg.magic = CONFIG_MAGIC;
  EEPROM.put(0, cfg);
  EEPROM.commit();
}

void startSetupPortal() {
  apMode = true;
  WiFi.mode(WIFI_AP);
  WiFi.softAP("ESP-Motion-Setup");
  Serial.print(F("SETUP_AP,ESP-Motion-Setup,"));
  Serial.println(WiFi.softAPIP());

  setupServer.on("/", HTTP_GET, []() {
    String html = F(
      "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
      "<title>ESP8266 Wi-Fi Scanner Setup</title>"
      "<style>body{font-family:system-ui;background:#0a1018;color:#e6eef8;padding:20px;max-width:420px;margin:auto}"
      "input{width:100%;padding:10px;margin:6px 0 14px;background:#121d2d;color:#fff;border:1px solid #2b425e;border-radius:6px;box-sizing:border-box}"
      "button{width:100%;padding:12px;background:#1d8f63;color:#fff;border:0;border-radius:6px;font-weight:700;font-size:15px}</style></head><body>"
      "<h2>ESP8266 Wi-Fi Scanner Setup</h2>"
      "<p>Enter your 2.4 GHz Wi-Fi credentials and your Tablet IP (e.g. 192.168.1.16) or LAN broadcast (192.168.1.255):</p>"
      "<form method='POST' action='/save'>"
      "<label>2.4 GHz Wi-Fi SSID</label><input name='ssid' value='"
    );
    html += String(cfg.ssid);
    html += F("'><label>Wi-Fi Password</label><input name='pass' type='password' value='");
    html += String(cfg.pass);
    html += F("'><label>Target IP (Tablet IP or 192.168.1.255)</label><input name='ip' value='");
    html += String(cfg.serverIp);
    html += F("'><label>Node Name</label><input name='node' value='");
    html += String(cfg.nodeName);
    html += F("'><button type='submit'>Save &amp; Reboot</button></form></body></html>");
    setupServer.send(200, "text/html", html);
  });

  setupServer.on("/save", HTTP_POST, []() {
    if (setupServer.hasArg("ssid")) strncpy(cfg.ssid, setupServer.arg("ssid").c_str(), sizeof(cfg.ssid) - 1);
    if (setupServer.hasArg("pass")) strncpy(cfg.pass, setupServer.arg("pass").c_str(), sizeof(cfg.pass) - 1);
    if (setupServer.hasArg("ip")) strncpy(cfg.serverIp, setupServer.arg("ip").c_str(), sizeof(cfg.serverIp) - 1);
    if (setupServer.hasArg("node") && setupServer.arg("node").length() > 0) {
      strncpy(cfg.nodeName, setupServer.arg("node").c_str(), sizeof(cfg.nodeName) - 1);
    }
    saveConfig();
    setupServer.send(200, "text/html", "<h3>Saved! Rebooting ESP8266...</h3>");
    delay(600);
    ESP.restart();
  });

  setupServer.begin();
}

void sendUdp(const char* payload) {
  // Send to configured target IP AND subnet broadcast so both Tablet Termux & PC can listen
  udp.beginPacket(cfg.serverIp, cfg.serverPort);
  udp.write((const uint8_t*)payload, strlen(payload));
  udp.endPacket();

  IPAddress ip = WiFi.localIP();
  IPAddress mask = WiFi.subnetMask();
  IPAddress bcast(
    (ip[0] & mask[0]) | (~mask[0] & 0xFF),
    (ip[1] & mask[1]) | (~mask[1] & 0xFF),
    (ip[2] & mask[2]) | (~mask[2] & 0xFF),
    (ip[3] & mask[3]) | (~mask[3] & 0xFF)
  );
  if (bcast.toString() != String(cfg.serverIp)) {
    udp.beginPacket(bcast, cfg.serverPort);
    udp.write((const uint8_t*)payload, strlen(payload));
    udp.endPacket();
  }
}

bool connectWiFi() {
  if (cfg.ssid[0] == '\0') return false;
  WiFi.mode(WIFI_STA);
  WiFi.setSleepMode(WIFI_NONE_SLEEP);
  WiFi.begin(cfg.ssid, cfg.pass);
  unsigned long t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) {
    digitalWrite(LED_BUILTIN, (millis() / 150) % 2);
    delay(100);
  }
  if (WiFi.status() == WL_CONNECTED) {
    digitalWrite(LED_BUILTIN, HIGH);
    udp.begin(cfg.serverPort);
    Serial.print(F("CONNECTED,"));
    Serial.println(WiFi.localIP());
    return true;
  }
  return false;
}

void emitScanResults(int n) {
  scanId++;
  char header[128];
  snprintf(
    header, sizeof(header),
    "{\"type\":\"scan_begin\",\"node\":\"%s\",\"scan_id\":%lu,\"count\":%d}",
    cfg.nodeName, (unsigned long)scanId, n
  );
  sendUdp(header);

  for (int i = 0; i < n; i++) {
    char ssidSafe[72];
    String s = WiFi.SSID(i);
    if (s.length() == 0) s = "<hidden>";
    jsonEscape(s, ssidSafe, sizeof(ssidSafe));

    char apMsg[240];
    snprintf(
      apMsg, sizeof(apMsg),
      "{\"type\":\"ap\",\"node\":\"%s\",\"scan_id\":%lu,\"bssid\":\"%s\",\"ssid\":\"%s\",\"ch\":%ld,\"rssi\":%ld,\"enc\":\"%s\"}",
      cfg.nodeName,
      (unsigned long)scanId,
      WiFi.BSSIDstr(i).c_str(),
      ssidSafe,
      (long)WiFi.channel(i),
      (long)WiFi.RSSI(i),
      encName(WiFi.encryptionType(i))
    );
    sendUdp(apMsg);
    Serial.println(apMsg);
  }

  char endMsg[96];
  snprintf(endMsg, sizeof(endMsg), "{\"type\":\"scan_end\",\"node\":\"%s\",\"scan_id\":%lu}", cfg.nodeName, (unsigned long)scanId);
  sendUdp(endMsg);
  WiFi.scanDelete();
}

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  digitalWrite(LED_BUILTIN, HIGH);
  Serial.begin(115200);
  delay(200);
  Serial.println(F("\nESP_WIFI_SCANNER_BOOT"));
  loadConfig();
  if (!connectWiFi()) {
    startSetupPortal();
  }
}

void loop() {
  if (apMode) {
    setupServer.handleClient();
    digitalWrite(LED_BUILTIN, (millis() / 600) % 2);
    return;
  }
  if (WiFi.status() != WL_CONNECTED) return;

  unsigned long now = millis();

  // Check async WiFi.scanNetworks() completion
  if (scanInFlight) {
    int n = WiFi.scanComplete();
    if (n >= 0) {
      scanInFlight = false;
      emitScanResults(n);
      lastScanMs = millis();
    } else if (n == -2) {
      scanInFlight = false;
    }
  } else if (now - lastScanMs >= SCAN_INTERVAL_MS) {
    scanInFlight = true;
    WiFi.scanNetworks(true, true); // async=true, show_hidden=true
  }

  // Stream live connected-AP RSSI at 20 Hz
  if (now - lastRssiMs >= RSSI_INTERVAL_MS) {
    lastRssiMs = now;
    seqNum++;
    char msg[160];
    snprintf(
      msg, sizeof(msg),
      "{\"type\":\"rssi\",\"node\":\"%s\",\"seq\":%lu,\"ms\":%lu,\"rssi\":%ld,\"ch\":%ld}",
      cfg.nodeName, (unsigned long)seqNum, now, (long)WiFi.RSSI(), (long)WiFi.channel()
    );
    sendUdp(msg);
  }
}
