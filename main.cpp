#include <WiFi.h>
#include <WiFiUdp.h>
#include <Wire.h>
#include <Seeed_Arduino_SSCMA.h>
#include <PN532_I2C.h>
#include <PN532.h>

// ==========================================
// NETWORK SETTINGS (iPhone Personal Hotspot)
// ==========================================
const char* ssid        = "iPhone";
const char* password    = "pokemonfan";
const char* target_ip   = "172.20.10.3"; // Verify with `ipconfig` on your laptop
const int   target_port = 5005;          // Outgoing telemetry (Camera + NFC -> Python)
const int   listen_port = 5006;          // Incoming motor commands (Python -> ESP32)

WiFiUDP udp;
SSCMA AI;
PN532_I2C pn532_i2c(Wire);
PN532 nfc(pn532_i2c);

// ==========================================
// MOTOR SETTINGS (DRV8833)
// ==========================================
const byte NSLEEP_PIN = D0; // GPIO2 -> DRV8833 nSleep
const byte AIN1_PIN   = D2; // GPIO4 -> DRV8833 AIN1
const byte AIN2_PIN   = D1; // GPIO3 -> DRV8833 AIN2

// Capped at 195/255 (~76%) so a fresh 4.2V 1S LiPo stays safe for the 3V GA12-N20
const byte MOTOR_PWM = 195;

// How long to wait after NFC scan before closing the gripper (ms)
const unsigned long GRAB_DELAY_MS = 4000;

// Auto-grab pulse vs. hold-to-spin watchdog timeout
const unsigned long AUTO_PULSE_MS   = 500;
const unsigned long HOLD_TIMEOUT_MS = 300; // Auto-stops if a Wi-Fi release packet drops
unsigned long currentPulseMs        = AUTO_PULSE_MS;

bool motorRunning = false;
bool motorReverse = false;
unsigned long motorStartTime = 0;

bool motorPending = false;
unsigned long motorTriggerTime = 0;

// Globals for tracking NFC/Camera state
char rfid_tag[40] = "";
bool cam_ok = false;
bool nfc_ok = false;

// One-shot latch: prevents the motor from ever firing a second time in flight
bool nfc_motor_triggered = false;

// ==========================================
// MOTOR FUNCTIONS (DRV8833 IN/IN CONTROL)
// ==========================================
void stopMotor() {
  analogWrite(AIN1_PIN, 0);
  analogWrite(AIN2_PIN, 0);
  digitalWrite(NSLEEP_PIN, LOW);
  motorRunning = false;
  motorPending = false;
  Serial.println("[MOTOR] Stopped.");
}

void runMotor(bool reverse, byte pwm, unsigned long durationMs = AUTO_PULSE_MS) {
  // Already spinning this direction: refresh watchdog timer without stuttering
  if (motorRunning && motorReverse == reverse) {
    motorStartTime = millis();
    currentPulseMs = durationMs;
    return;
  }

  analogWrite(AIN1_PIN, 0);
  analogWrite(AIN2_PIN, 0);
  digitalWrite(NSLEEP_PIN, HIGH);
  delay(5);

  if (reverse) {
    analogWrite(AIN1_PIN, 0);
    analogWrite(AIN2_PIN, pwm);
  } else {
    analogWrite(AIN1_PIN, pwm);
    analogWrite(AIN2_PIN, 0);
  }

  motorRunning = true;
  motorReverse = reverse;
  motorStartTime = millis();
  currentPulseMs = durationMs;

  Serial.printf("[MOTOR] Started (%s) for %lu ms. PWM = %d/255\n", reverse ? "REV" : "FWD", durationMs, pwm);
}

void handleMotorCommand(char cmd, const char* source) {
  if (cmd == '1') {
    runMotor(false, 64, HOLD_TIMEOUT_MS);
  } else if (cmd == '4' || cmd == 'f' || cmd == 'F') {
    runMotor(false, MOTOR_PWM, HOLD_TIMEOUT_MS);
  } else if (cmd == 'r' || cmd == 'R') {
    runMotor(true, MOTOR_PWM, HOLD_TIMEOUT_MS);

    // Only clear & send UDP reset once per hold, not on every 80 ms heartbeat
    if (nfc_motor_triggered || rfid_tag[0] != '\0') {
      Serial.printf("[%s] 'r' -> Re-arming NFC\n", source);
      nfc_motor_triggered = false;
      rfid_tag[0] = '\0';

      udp.beginPacket(target_ip, target_port);
      udp.print("{\"rfid_tag\": null}");
      udp.endPacket();
    }
  } else if (cmd == 's' || cmd == 'S') {
    if (motorRunning) {
      Serial.printf("[%s] 's' -> Stopping motor\n", source);
      stopMotor();
    }
  }
}

// ==========================================
// SETUP
// ==========================================
void setup() {
  Serial.begin(115200);
  delay(2000);

  // ---- 1. Initialize Motor Pins ----
  pinMode(NSLEEP_PIN, OUTPUT);
  pinMode(AIN1_PIN, OUTPUT);
  pinMode(AIN2_PIN, OUTPUT);
  stopMotor();

  // ---- 2. Initialize NFC FIRST (before Wi-Fi power spikes) ----
  Wire.begin(D4, D5);
  Serial.println("[NFC] Starting PN532 on I2C...");
  nfc.begin();
  for (int i = 1; i <= 3 && !nfc_ok; i++) {
    uint32_t ver = nfc.getFirmwareVersion();
    if (ver) {
      Serial.printf("[NFC] Found PN5%02X\n", (ver >> 24) & 0xFF);
      nfc.SAMConfig();
      nfc.setPassiveActivationRetries(0x01);
      nfc_ok = true;
    } else {
      delay(500);
    }
  }

  // ---- 3. Wi-Fi & UDP Listener ----
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false); // Prevent Wi-Fi power-save drops on hotspot
  delay(200);

  Serial.printf("[WIFI] Connecting to %s", ssid);
  WiFi.begin(ssid, password);
  WiFi.setTxPower(WIFI_POWER_11dBm); // Apply after WiFi.begin(); safe from brownouts

  unsigned long startAttempt = millis();
  while (WiFi.status() != WL_CONNECTED && (millis() - startAttempt < 15000)) {
    delay(500);
    Serial.print(".");
  }

  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf("\n[WIFI] Connected, IP: %s\n", WiFi.localIP().toString().c_str());
    udp.begin(listen_port);
    Serial.printf("[WIFI] Listening for motor commands on UDP port %d\n", listen_port);
  } else {
    Serial.printf("\n[WIFI] FAILED (status=%d). Scanning 2.4GHz networks:\n", WiFi.status());
    WiFi.disconnect(false); // Stop active connect attempt before scanning
    delay(200);
    int n = WiFi.scanNetworks();
    Serial.printf("[WIFI] Found %d networks:\n", n);
    for (int i = 0; i < n; i++) {
      Serial.printf("  - %s (RSSI: %d, Ch: %d)\n", WiFi.SSID(i).c_str(), WiFi.RSSI(i), WiFi.channel(i));
    }
  }

  // ---- 4. Initialize Camera (UART on D7/D6) ----
  Serial.println("[CAM] Starting Grove Vision AI V2 on UART...");
  Serial1.setRxBufferSize(4096);
  Serial1.begin(921600, SERIAL_8N1, D7, D6); // D7 = GPIO20 (RX), D6 = GPIO21 (TX)

  for (int i = 1; i <= 5 && !cam_ok; i++) {
    Serial.printf("[CAM] Connection attempt %d/5...\n", i);
    cam_ok = AI.begin(&Serial1);
    if (!cam_ok) delay(1000);
  }

  if (cam_ok) {
    Serial.println("[CAM] Connected successfully!");
  } else {
    Serial.println("[CAM] FAILED to connect. Check wiring/power.");
  }

  Serial.println("[SYSTEM] Setup complete.");
}

// ==========================================
// MAIN LOOP
// ==========================================
void loop() {
  // --- 1A. PROCESS SERIAL COMMANDS (USB testing) ---
  if (Serial.available() > 0) {
    handleMotorCommand(Serial.read(), "SERIAL");
  }

  // --- 1B. PROCESS WIRELESS UDP COMMANDS (Python 'f', 'r', 's') ---
  int packetSize = udp.parsePacket();
  if (packetSize > 0) {
    char cmd = udp.read();
    // Flush any remaining bytes in the packet
    while (udp.available()) udp.read();
    handleMotorCommand(cmd, "UDP");
  }

  // --- 2. MANAGE MOTOR DELAY & TIMEOUT ---
  if (motorPending && (millis() - motorTriggerTime >= GRAB_DELAY_MS)) {
    motorPending = false;
    Serial.println("[AUTONOMY] Delay complete! Closing gripper now.");
    runMotor(false, MOTOR_PWM); // Uses AUTO_PULSE_MS by default
  }

  if (motorRunning && (millis() - motorStartTime >= currentPulseMs)) {
    stopMotor();
  }

  // --- 3. PROCESS NFC (50ms timeout) ---
  if (nfc_ok) {
    uint8_t uid[7] = {0};
    uint8_t uidLength = 0;

    if (nfc.readPassiveTargetID(PN532_MIFARE_ISO14443A, uid, &uidLength, 50)) {
      char hex[24];
      int p = 0;
      for (uint8_t i = 0; i < uidLength; i++) {
        p += snprintf(hex + p, sizeof(hex) - p, i ? " %02X" : "%02X", uid[i]);
      }

      char tag[40];
      if (strcmp(hex, "40 1F 2B 2A") == 0) snprintf(tag, sizeof(tag), "%s (red cube)", hex);
      else                                 snprintf(tag, sizeof(tag), "%s", hex);

      if (strcmp(tag, rfid_tag) != 0) Serial.printf("[NFC] Scanned: %s\n", tag);
      strcpy(rfid_tag, tag);

      // Send NFC tag to Python IMMEDIATELY without waiting for AI.invoke()
      String nfc_payload = "{\"rfid_tag\": \"" + String(rfid_tag) + "\"}";
      udp.beginPacket(target_ip, target_port);
      udp.print(nfc_payload);
      udp.endPacket();

      // MOTOR TRIGGER (ONE-SHOT LATCH WITH NON-BLOCKING DELAY)
      if (!nfc_motor_triggered) {
        Serial.printf("[AUTONOMY] Tag detected! Waiting %lu ms before closing gripper...\n", GRAB_DELAY_MS);
        motorPending = true;
        motorTriggerTime = millis();
        nfc_motor_triggered = true; // Stays locked until 'r' is pressed or board resets
      }
    }
  }

  // --- 4. PROCESS CAMERA & NETWORK ---
  if (cam_ok) {
    if (!AI.invoke(1, false, false)) {
      bool has_tag = (rfid_tag[0] != '\0');
      bool has_boxes = (AI.boxes().size() > 0);

      if (has_boxes) {
        Serial.printf("[CAM] Box -> x:%d, y:%d, w:%d, h:%d | score:%d | target:%d\n",
                      AI.boxes()[0].x,
                      AI.boxes()[0].y,
                      AI.boxes()[0].w,
                      AI.boxes()[0].h,
                      AI.boxes()[0].score,
                      AI.boxes()[0].target);
      }

      if (has_tag || has_boxes) {
        String json_payload = "{";

        if (has_tag) {
          json_payload += "\"rfid_tag\": \"" + String(rfid_tag) + "\"";
          if (has_boxes) json_payload += ", ";
        }

        if (has_boxes) {
          json_payload += "\"boxes\": [[";
          json_payload += String(AI.boxes()[0].x) + ",";
          json_payload += String(AI.boxes()[0].y) + ",";
          json_payload += String(AI.boxes()[0].w) + ",";
          json_payload += String(AI.boxes()[0].h) + ",";
          json_payload += String(AI.boxes()[0].score) + ",";
          json_payload += String(AI.boxes()[0].target);
          json_payload += "]]";
        }

        json_payload += "}";

        Serial.println("Data: " + json_payload);

        udp.beginPacket(target_ip, target_port);
        udp.print(json_payload);
        udp.endPacket();
      }
    }
  }
}
