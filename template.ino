#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <HTTPUpdate.h>
#include <WiFiManager.h>
#include <WebSocketsClient.h>
#include <ArduinoJson.h>
#include <Preferences.h>

// ===== ตั้งค่าลิงก์ GitHub Gist ที่เก็บ URL เซิร์ฟเวอร์ล่าสุด (จะใส่ตอนจบเฟส 1) =====
const char* GIST_RAW_URL = "PUT_YOUR_GIST_RAW_URL_HERE";

WebSocketsClient webSocket;
Preferences prefs;
TaskHandle_t userTaskHandle = NULL;
SemaphoreHandle_t wsMutex;

String serverHost = "";
String pendingOtaUrl = "";
bool wsConnected = false;
bool safeMode = false;
bool bootConfirmed = false;

// ฟังก์ชันให้โค้ดผู้ใช้ส่งข้อความไปโผล่ในแชท Minecraft แทน Serial.println
void mcPrint(const String& msg) {
  Serial.println("[MC] " + msg);
  if (wsConnected && xSemaphoreTake(wsMutex, pdMS_TO_TICKS(100)) == pdTRUE) {
    JsonDocument doc;
    doc["type"] = "log";
    doc["msg"] = msg;
    String out;
    serializeJson(doc, out);
    webSocket.sendTXT(out);
    xSemaphoreGive(wsMutex);
  }
}

// ===== จุดแทรกโค้ด C++ ของผู้ใช้ (รันบน Core 1) =====
/* __USER_CODE__ */
// ===================================================

// Task บน Core 1: รันโค้ดผู้ใช้แยกจากระบบเครือข่าย
void userTask(void* pvParameters) {
  userSetup();
  for (;;) {
    userLoop();
    vTaskDelay(1); // กัน Watchdog ตัดแม้ผู้ใช้ไม่ได้ใส่ delay()
  }
}

// ดึงชื่อโดเมนล่าสุดของเซิร์ฟเวอร์จาก GitHub Gist
String fetchServerHost() {
  String urlStr = String(GIST_RAW_URL);
  if (!urlStr.startsWith("http")) return "";

  WiFiClientSecure client;
  client.setInsecure();
  HTTPClient http;
  http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);

  if (http.begin(client, urlStr)) {
    int code = http.GET();
    if (code == HTTP_CODE_OK) {
      String payload = http.getString();
      payload.trim();
      payload.replace("https://", "");
      payload.replace("http://", "");
      payload.replace("wss://", "");
      int slashIdx = payload.indexOf('/');
      if (slashIdx > 0) payload = payload.substring(0, slashIdx);
      http.end();
      return payload;
    }
    http.end();
  }
  return "";
}

// โหลดและอัปเดตเฟิร์มแวร์ .bin ผ่าน Wi-Fi (OTA)
void performOTA(const String& otaUrl) {
  Serial.println("เริ่มดาวน์โหลด OTA: " + otaUrl);
  // หยุดโค้ดผู้ใช้บน Core 1 ก่อนเขียน Flash เพื่อความปลอดภัย
  if (userTaskHandle != NULL) {
    vTaskDelete(userTaskHandle);
    userTaskHandle = NULL;
  }

  WiFiClientSecure client;
  client.setInsecure();
  httpUpdate.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);

  t_httpUpdate_return ret = httpUpdate.update(client, otaUrl);
  if (ret == HTTP_UPDATE_FAILED) {
    Serial.printf("OTA ล้มเหลว (%d): %s\n",
      httpUpdate.getLastError(),
      httpUpdate.getLastErrorString().c_str());
    ESP.restart();
  }
}

// จัดการข้อความ WebSocket จาก Compile Server
void onWsEvent(WStype_t type, uint8_t* payload, size_t length) {
  switch (type) {
    case WStype_CONNECTED: {
      wsConnected = true;
      Serial.println("เชื่อม Compile Server สำเร็จ!");
      JsonDocument doc;
      doc["type"] = "hello";
      doc["safeMode"] = safeMode;
      String out;
      serializeJson(doc, out);
      webSocket.sendTXT(out);
      break;
    }
    case WStype_DISCONNECTED:
      wsConnected = false;
      Serial.println("หลุดจาก Compile Server");
      break;
    case WStype_TEXT: {
      JsonDocument doc;
      if (deserializeJson(doc, payload, length)) return;
      const char* msgType = doc["type"];
      if (msgType && strcmp(msgType, "ota") == 0) {
        pendingOtaUrl = doc["url"].as<String>();
      }
      break;
    }
    default:
      break;
  }
}

// Task บน Core 0: ดูแล Wi-Fi, ยืนยันการบูต, WebSocket และ OTA
void systemTask(void* pvParameters) {
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);

  WiFiManager wm;
  wm.setConnectTimeout(20);
  wm.setConfigPortalTimeout(180);
  if (!wm.autoConnect("ESP32-MC-Setup")) {
    Serial.println("ตั้งค่า Wi-Fi ไม่สำเร็จ รีสตาร์ทใหม่...");
    ESP.restart();
  }

  Serial.print("ต่อ Wi-Fi แล้ว IP: ");
  Serial.println(WiFi.localIP());

  // วนหา URL ของเซิร์ฟเวอร์จาก Gist จนกว่าจะได้
  while (serverHost.length() == 0) {
    serverHost = fetchServerHost();
    if (serverHost.length() == 0) {
      Serial.println("ยังไม่ได้ URL จาก Gist ลองใหม่ใน 5 วินาที...");
      vTaskDelay(pdMS_TO_TICKS(5000));
    }
  }

  Serial.println("กำลังเชื่อม Server: " + serverHost);
  webSocket.beginSSL(serverHost.c_str(), 443, "/esp32");
  webSocket.onEvent(onWsEvent);
  webSocket.setReconnectInterval(5000);
  webSocket.enableHeartbeat(15000, 3000, 2);

  for (;;) {
    webSocket.loop();

    // ถ้ารันนิ่งเกิน 15 วินาที ให้ล้างตัวนับแครชกลับเป็น 0
    if (!bootConfirmed && millis() > 15000) {
      prefs.begin("sys", false);
      prefs.putInt("crash", 0);
      prefs.end();
      bootConfirmed = true;
      Serial.println("ระบบทำงานเสถียรแล้ว (Reset Crash Counter)");
    }

    // ถ้ามีคำสั่ง OTA เข้ามาให้เริ่มอัปเดตทันที
    if (pendingOtaUrl.length() > 0) {
      String url = pendingOtaUrl;
      pendingOtaUrl = "";
      performOTA(url);
    }

    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(0, INPUT_PULLUP); // ปุ่ม BOOT บนบอร์ด
  wsMutex = xSemaphoreCreateMutex();

  // เช็กระบบกู้ชีพ 2 ชั้น: กดปุ่ม BOOT ค้างตอนเปิดไฟ หรือ แครชติดกัน 3 รอบ
  prefs.begin("sys", false);
  int crashCount = prefs.getInt("crash", 0);
  if (digitalRead(0) == LOW || crashCount >= 3) {
    safeMode = true;
    prefs.putInt("crash", 0);
    Serial.println("!!! เข้าสู่ SAFE MODE (ข้ามโค้ดผู้ใช้ รอรับ OTA ใหม่) !!!");
  } else {
    prefs.putInt("crash", crashCount + 1);
  }
  prefs.end();

  // เปิด Core 0 รันระบบเครือข่ายและ OTA เสมอ
  xTaskCreatePinnedToCore(systemTask, "SystemTask", 16384, NULL, 1, NULL, 0);

  // เปิด Core 1 รันโค้ดผู้ใช้ (เฉพาะตอนไม่ได้อยู่ใน Safe Mode)
  if (!safeMode) {
    xTaskCreatePinnedToCore(userTask, "UserTask", 8192, NULL, 1, &userTaskHandle, 1);
  }
}

void loop() {
  vTaskDelay(pdMS_TO_TICKS(1000));
}
