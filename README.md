# Raytheon-Challenge-UAV-for-Oakland
# Autonomous Voice-Controlled Micro-Drone & NFC Payload System
**Raytheon Engineering Challenge** | **Role: Electrical & Embedded Systems Lead**

An offline, voice-commanded autonomous micro-UAV system built on the **Crazyflie 2.X** platform with **Lighthouse** global positioning and a custom **XIAO ESP32-C3** mechatronic payload. The system translates natural spoken commands into precision flight maneuvers, autonomously lands over a target at the calibrated Lighthouse origin, and executes an onboard NFC-triggered gripper capture—completely offline.

---

## Electrical & Embedded Highlights (My Contributions)

As **Electrical Lead**, I designed the onboard payload power distribution, sensor integration, and embedded C++ firmware (`main.ino`) to operate reliably within the strict weight and current constraints of a micro-quadcopter:

* **Isolated Power & Brownout Mitigation:** Separated the high-current motor load onto a dedicated **3.7V 1S LiPo** feeding a **DRV8833** H-bridge (with common ground to the XIAO ESP32-C3) and engineered a power-safe boot sequence that initializes the **PN532 NFC** board over I2C *before* starting Wi-Fi (capped at `11 dBm` TX power) to eliminate I2C brownouts during radio startup spikes.
* **Motor Protection & Control:** Capped DRV8833 PWM duty cycle at `195/255` (~76%) so a freshly charged 4.2V 1S LiPo safely drives the **3V GA12-N20** gripper motor without over-voltage damage.
* **Autonomous One-Shot Grab & Watchdog:** Implemented a non-blocking 4-second landing delay and one-shot NFC latch (`nfc_motor_triggered`) so the gripper closes automatically once settled over the target cube and cannot double-fire in flight until manually re-armed (`r`). Added a **300 ms UDP watchdog** (`HOLD_TIMEOUT_MS`) for smooth hold-to-spin manual jogs that fail-safe to stop if a Wi-Fi packet drops.
* **Multi-Bus Sensor Fusion:** Integrated a **PN532 V3 NFC** reader (I2C) and **Grove Vision AI V2** camera (921600 baud UART) on the XIAO ESP32-C3, streaming real-time JSON telemetry to the ground station over Wi-Fi UDP.

---

## Hardware Architecture

| Subsystem | Component | Interface / Notes |
| :--- | :--- | :--- |
| **Airframe & Positioning** | Bitcraze Crazyflie 2.X + Lighthouse Deck | Crazyradio 2.4 GHz (`cflib`), global XYZ calibration via `cfclient` |
| **Payload Co-Processor** | Seeed Studio XIAO ESP32-C3 | Wi-Fi UDP (`5005` TX telemetry / `5006` RX motor commands) |
| **Vision Sensor** | Grove Vision AI V2 | UART (`921600` baud, D7 RX / D6 TX) for onboard object detection |
| **NFC Sensor** | PN532 V3 Module | I2C (D4 SDA / D5 SCL) for target UID verification & auto-grab |
| **Gripper Actuation** | WWZMDiB DRV8833 + 3V GA12-N20 Motor | PWM on D1/D2, `nSleep` on D0, isolated 3.7V 1S Urgenex LiPo |

## System Architecture

1. **Voice & NLP (`app.py`):** Captures operator speech offline using **Vosk** with a constrained drone grammar, parses intent into strict JSON via local **Ollama (`llama3.2:3b`)**, and enforces Python guardrails to prevent axis drift or misclassified commands.
2. **Flight & Telemetry Backend (`main.py`):** Locks onto the drone's real Lighthouse coordinates before takeoff, executes `TAKEOFF`, `GOTO`, `MOVE`, `TRACK`, `GRAB`, and `LAND` behaviors, ingests ESP32 telemetry on UDP `5005`, and transmits manual motor heartbeats on UDP `5006`.
3. **Onboard Payload (`main.ino`):** Polls NFC and vision inference in real time, streams target bounding boxes and tag IDs to the PyQt6 Mission Control dashboard, and executes the NFC auto-grab upon landing.

## Repository Structure

* **`app.py`** — Main PyQt6 desktop application and entry point. Automatically launches the FastAPI backend and local Ollama server, renders live Lighthouse XYZ telemetry, NFC alerts, and a 2D camera target radar, and runs the offline voice-to-JSON pipeline.
* **`main.py`** — FastAPI flight controller and telemetry backend. Connects to the Crazyflie over Crazyradio (`cflib`), locks onto calibrated Lighthouse global coordinates, executes autonomous flight routines, receives ESP32 vision/NFC telemetry over UDP (`5005`), and handles hold-to-spin gripper controls (`f`/`r` over UDP `5006`) plus emergency hotkeys.
* **`main.ino`** — C++ Arduino firmware for the onboard XIAO ESP32-C3 payload. Manages power-safe I2C/Wi-Fi/UART startup, streams NFC tag IDs and camera bounding boxes over UDP (`5005`), runs the one-shot NFC auto-grab routine, and listens on UDP (`5006`) for DRV8833 gripper commands with a 300 ms safety watchdog.
* **`ui_mission_control.py`** — Auto-generated Python UI layout compiled from `mission_control.ui` via `pyuic6`.
* **`mission_control.ui`** — Qt Designer XML source file for the Mission Control GUI layout.

## Operator Controls & Safety

### Voice Commands
* **`"takeoff"` / `"land"`** — Arms and hovers at `0.50 m` / lands cleanly.
* **`"go to x equals 0.5 y equals negative 0.2"`** — Absolute Lighthouse positioning (omitted axes hold current position; `z` has a 10 cm safety floor).
* **`"go to origin"` / `"go home"`** — Flies to calibrated Lighthouse `(0.0, 0.0, 0.50)`.
* **`"up"` / `"down"` / `"left"` / `"right"` / `"forward"` / `"back"`** — Relative position nudges.
* **`"grab"` / `"pickup"`** — Flies to the Lighthouse origin, lands on the drone's legs over the target cube, disarms props, and lets the onboard PN532 NFC latch close the gripper automatically.
* **`"track"`** — Engages proportional visual hover tracking using the Grove Vision AI bounding box.

### Keyboard Overrides & Gripper Controls
* **`Spacebar`** — Immediate manual `LAND` override.
* **`Esc`** — Emergency process kill.
* **Hold `f`** — Manual gripper close (80 ms UDP heartbeat).
* **Hold `r`** — Manual gripper open & re-arms the one-shot NFC grab latch.

## Quick Start

1. **Flash Payload Firmware:** Open `main.ino` in Arduino IDE, update `ssid`, `password`, and `target_ip` (your ground station's IP on the 2.4 GHz hotspot), and flash to the **XIAO ESP32-C3**.
2. **Calibrate Lighthouse:** Set your arena origin in `cfclient`, then close `cfclient` to release the Crazyradio dongle.
3. **Verify Local Models:** Ensure **Ollama** has `llama3.2:3b` pulled and the **Vosk** model folder is present at the configured path in `app.py`.
4. **Launch Mission Control:**
   ```bash
   python app.py
