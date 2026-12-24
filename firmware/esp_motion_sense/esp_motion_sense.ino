/*
 * ESP Motion Sense — ESP8266 Wi-Fi RSSI RF Motion Sensor Firmware
 *
 * Connects normally to YOUR OWN Wi-Fi access point (no monitor mode, no sniffing)
 * and streams high-rate (~40 Hz) link RSSI telemetry via UDP JSON to the Python
 * visualizer server, plus CSV lines over 115200-baud USB serial.
 *
 * Configuration options:
 *   1. Edit DEFAULT_WIFI_SSID / DEFAULT_WIFI_PASS / DEFAULT_SERVER_IP below before compiling, OR
 *   2. If Wi-Fi cannot connect, join the ESP8266's own setup AP "ESP-Motion-Setup"
 *      and open http://192.168.4.1/ from your tablet to save Wi-Fi & server IP into EEPROM, OR
 *   3. Send over USB serial (115200 baud):
 *        SET <ssid>|<password>|<server_ip>|<node_name>
 *        STATUS
 *        RESET
 */

#include <Arduino.h>
#include <EEPROM.h>
#include <ESP8266WebServer.h>
#include <ESP8266WiFi.h>
#include <WiFiUdp.h>

// ---- Default compile-time configuration (override via Setup AP or Serial) ----
#define DEFAULT_WIFI_SSID   ""
#define DEFAULT_WIFI_PASS   ""
#define DEFAULT_SERVER_IP   "192.168.1.13"
#define DEFAULT_SERVER_PORT 9876
#define DEFAULT_NODE_NAME   "esp8266-1"

// Sampling interval: 20 ms = 50 Hz low-latency RSSI stream
static const unsigned long SAMPLE_INTERVAL_MS = 20;
static const uint32_t CONFIG_MAGIC = 0x4D534E53; // "MSNS"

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
uint32_t seqNum = 0;
unsigned long lastSampleMs = 0;
unsigned long alertLedUntilMs = 0;
String serialBuf;

void loadConfig() {
  EEPROM.begin(sizeof(SensorConfig) + 16);
  EEPROM.get(0, cfg);
  if (cfg.magic != CONFIG_MAGIC) {
    memset(&cfg, 0, sizeof(cfg));
    cfg.magic = CONFIG_MAGIC;
    strncpy(cfg.ssid, DEFAULT_WIFI_SSID, sizeof(cfg.ssid) - 1);
    strncpy(cfg.pass, DEFAULT_WIFI_PASS, sizeof(cfg.pass) - 1);
    strncpy(cfg.serverIp, DEFAULT_SERVER_IP, sizeof(cfg.serverIp) - 1);
    cfg.serverPort = DEFAULT_SERVER_PORT;
    strncpy(cfg.nodeName, DEFAULT_NODE_NAME, sizeof(cfg.nodeName) - 1);
  }
  if (cfg.serverPort == 0) cfg.serverPort = DEFAULT_SERVER_PORT;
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
  IPAddress ip = WiFi.softAPIP();
  Serial.print(F("SETUP_AP,ESP-Motion-Setup,"));
  Serial.println(ip);

  setupServer.on("/", HTTP_GET, []() {
    String html = F(
      "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
      "<title>ESP Motion Sense Setup</title>"
      "<style>body{font-family:system-ui;background:#0a1018;color:#e6eef8;padding:20px;max-width:420px;margin:auto}"
      "input{width:100%;padding:10px;margin:6px 0 14px;background:#121d2d;color:#fff;border:1px solid #2b425e;border-radius:6px;box-sizing:border-box}"
      "button{width:100%;padding:12px;background:#1d8f63;color:#fff;border:0;border-radius:6px;font-weight:700;font-size:15px}</style></head><body>"
      "<h2>ESP8266 RF Motion Sensor</h2><p>Enter your Wi-Fi router credentials and the visualizer server IP:</p>"
      "<form method='POST' action='/save'>"
      "<label>Wi-Fi SSID</label><input name='ssid' value='"
    );
    html += String(cfg.ssid);
    html += F("'><label>Wi-Fi Password</label><input name='pass' type='password' value='");
    html += String(cfg.pass);
    html += F("'><label>Visualizer Server IP</label><input name='ip' value='");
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

bool connectWiFi() {
  if (cfg.ssid[0] == '\0') return false;
  WiFi.mode(WIFI_STA);
  WiFi.setSleepMode(WIFI_NONE_SLEEP); // Keep radio awake for low-latency RSSI updates
  WiFi.begin(cfg.ssid, cfg.pass);
  Serial.print(F("CONNECTING,"));
  Serial.println(cfg.ssid);

  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 15000) {
    digitalWrite(LED_BUILTIN, (millis() / 150) % 2);
    delay(100);
  }
  if (WiFi.status() == WL_CONNECTED) {
    digitalWrite(LED_BUILTIN, HIGH); // Active-low LED off
    udp.begin(cfg.serverPort);
    Serial.print(F("CONNECTED,"));
    Serial.print(WiFi.localIP());
    Serial.print(F(",SERVER,"));
    Serial.print(cfg.serverIp);
    Serial.print(':');
    Serial.println(cfg.serverPort);
    return true;
  }
  return false;
}

void handleSerialCommand(const String& line) {
  String cmd = line;
  cmd.trim();
  if (cmd.length() == 0) return;

  if (cmd.equalsIgnoreCase("STATUS")) {
    Serial.print(F("STATUS,ssid="));
    Serial.print(cfg.ssid);
    Serial.print(F(",server="));
    Serial.print(cfg.serverIp);
    Serial.print(':');
    Serial.print(cfg.serverPort);
    Serial.print(F(",ip="));
    Serial.print(WiFi.localIP());
    Serial.print(F(",rssi="));
    Serial.println(WiFi.RSSI());
    return;
  }
  if (cmd.equalsIgnoreCase("RESET")) {
    cfg.magic = 0;
    EEPROM.put(0, cfg);
    EEPROM.commit();
    Serial.println(F("OK,RESET"));
    delay(200);
    ESP.restart();
  }
  if (cmd.startsWith("SET ")) {
    // Format: SET ssid|password|server_ip|node_name
    String body = cmd.substring(4);
    int p1 = body.indexOf('|');
    int p2 = p1 >= 0 ? body.indexOf('|', p1 + 1) : -1;
    int p3 = p2 >= 0 ? body.indexOf('|', p2 + 1) : -1;
    if (p1 > 0 && p2 > p1) {
      String s = body.substring(0, p1);
      String p = body.substring(p1 + 1, p2);
      String ip = p3 > p2 ? body.substring(p2 + 1, p3) : body.substring(p2 + 1);
      String nd = p3 > p2 ? body.substring(p3 + 1) : String(cfg.nodeName);
      strncpy(cfg.ssid, s.c_str(), sizeof(cfg.ssid) - 1);
      strncpy(cfg.pass, p.c_str(), sizeof(cfg.pass) - 1);
      if (ip.length() > 0) strncpy(cfg.serverIp, ip.c_str(), sizeof(cfg.serverIp) - 1);
      if (nd.length() > 0) strncpy(cfg.nodeName, nd.c_str(), sizeof(cfg.nodeName) - 1);
      saveConfig();
      Serial.println(F("OK,SAVED_REBOOTING"));
      delay(300);
      ESP.restart();
    } else {
      Serial.println(F("ERR,Use: SET ssid|pass|server_ip|node_name"));
    }
  }
}

void pollSerial() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (serialBuf.length() > 0) {
        handleSerialCommand(serialBuf);
        serialBuf = "";
      }
    } else if (serialBuf.length() < 160) {
      serialBuf += c;
    }
  }
}

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  digitalWrite(LED_BUILTIN, HIGH);
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.println(F("ESP_MOTION_SENSE_BOOT"));

  loadConfig();
  if (!connectWiFi()) {
    startSetupPortal();
  }
}

void loop() {
  pollSerial();

  if (apMode) {
    setupServer.handleClient();
    digitalWrite(LED_BUILTIN, (millis() / 600) % 2);
    return;
  }

  // Check for server motion alert feedback packets over UDP
  int pktLen = udp.parsePacket();
  if (pktLen > 0) {
    char reply[32];
    int n = udp.read(reply, sizeof(reply) - 1);
    if (n > 0) {
      reply[n] = '\0';
      if (strncmp(reply, "ALERT", 5) == 0) {
        alertLedUntilMs = millis() + 350;
      }
    }
  }

  // Drive onboard LED (active low) during motion alerts
  digitalWrite(LED_BUILTIN, (millis() < alertLedUntilMs) ? LOW : HIGH);

  unsigned long now = millis();
  if (now - lastSampleMs < SAMPLE_INTERVAL_MS) return;
  lastSampleMs = now;

  if (WiFi.status() != WL_CONNECTED) return;

  int32_t rssi = WiFi.RSSI();
  int32_t ch = WiFi.channel();
  seqNum++;

  char payload[160];
  snprintf(
    payload,
    sizeof(payload),
    "{\"node\":\"%s\",\"seq\":%lu,\"ms\":%lu,\"rssi\":%ld,\"ch\":%ld}",
    cfg.nodeName,
    (unsigned long)seqNum,
    now,
    (long)rssi,
    (long)ch
  );

  // Transmit UDP telemetry packet (also triggers fresh AP ACK for crisp RSSI updates)
  udp.beginPacket(cfg.serverIp, cfg.serverPort);
  udp.write((const uint8_t*)payload, strlen(payload));
  udp.endPacket();

  // Emit compact CSV over USB serial for wired debugging/logging
  Serial.print(F("RSSI,"));
  Serial.print(now);
  Serial.print(',');
  Serial.print(seqNum);
  Serial.print(',');
  Serial.print(rssi);
  Serial.print(',');
  Serial.println(ch);
}
