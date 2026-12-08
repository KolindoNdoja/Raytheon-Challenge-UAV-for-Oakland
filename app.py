import sys
import subprocess
import time
import requests
import json
import speech_recognition as sr
import vosk
from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget, QLabel
from PyQt6.QtCore import QThread, pyqtSignal, QTimer, Qt
from PyQt6.QtGui import QPainter, QPen
from ui_mission_control import Ui_MainWindow

SERVER_URL = "http://127.0.0.1:8000/api/mission"
STATUS_URL = "http://127.0.0.1:8000/api/status"
TEST_URL = "http://127.0.0.1:8000/api/test_link"
OLLAMA_URL = "http://localhost:11434/api/generate"

# Load Vosk once at startup instead of reloading on every voice command
vosk.SetLogLevel(-1)
VOSK_MODEL_PATH = r"C:\Users\kolin\Downloads\drone\model"
try:
    VOSK_MODEL = vosk.Model(VOSK_MODEL_PATH)
except Exception:
    VOSK_MODEL = None

SYSTEM_PROMPT = """
You are a mission parser agent for an autonomous Crazyflie drone.
Convert the user's casual command into a JSON mission update.
Allowed behavior schema: {"behavior": "TAKEOFF" | "LAND" | "GOTO" | "MOVE" | "TRACK" | "GRAB", "x": float | null, "y": float | null, "z": float | null}

Rules:
- Use "TRACK" if the user wants to visually follow, lock onto, or center over an object.
- If the user says "grab", "grab cube", or "pickup", output {"behavior": "GRAB", "x": 0.0, "y": 0.0, "z": null}.
- Use "GOTO" for ANY absolute coordinate or axis assignment (e.g., "go to x equals 1 y equals 0.5", "x equals 0.2", "z equals 0.15"). NEVER use "MOVE" when "x", "y", "z", or "equals" is mentioned. Set any omitted axis to null so the drone holds its current position on that axis.
- If the user says "go to origin" or "go home", output {"behavior": "GOTO", "x": 0.0, "y": 0.0, "z": 0.5}.
- Use "MOVE" ONLY for relative directions ("up", "down", "forward", "back", "left", "right"):
  - "up" is positive z, "down" is negative z (default 0.2 if no distance given, e.g., "go down" -> {"behavior": "MOVE", "x": 0.0, "y": 0.0, "z": -0.2}).
  - "forward" is positive x, "back" is negative x.
  - "left" is positive y, "right" is negative y.
- Translate spoken numbers and symbols (e.g., "point two", "negative one point five") into actual floats.
Return ONLY valid JSON.
"""

class RadarWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumSize(240, 240)
        self.target_box = None
        self.camera_res = 240

    def update_target(self, box):
        if box and len(box) == 4:
            self.target_box = box
        else:
            self.target_box = None
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)

        pen = QPen(Qt.GlobalColor.darkGreen, 1, Qt.PenStyle.DashLine)
        painter.setPen(pen)
        mid_x, mid_y = self.width() // 2, self.height() // 2
        painter.drawLine(mid_x, 0, mid_x, self.height())
        painter.drawLine(0, mid_y, self.width(), mid_y)

        if self.target_box:
            x, y, w, h = self.target_box
            scale_x = self.width() / self.camera_res
            scale_y = self.height() / self.camera_res

            draw_x = int((x - w / 2) * scale_x)
            draw_y = int((y - h / 2) * scale_y)

            painter.setPen(QPen(Qt.GlobalColor.red, 3))
            painter.drawRect(draw_x, draw_y, int(w * scale_x), int(h * scale_y))

class VoiceWorker(QThread):
    log_signal = pyqtSignal(str)
    command_signal = pyqtSignal(dict)

    def run(self):
        if VOSK_MODEL is None:
            self.log_signal.emit(f"[ERROR] Vosk model not found at {VOSK_MODEL_PATH}")
            return

        recognizer = sr.Recognizer()

        with sr.Microphone() as source:
            self.log_signal.emit("[VOICE] Listening for command...")
            recognizer.adjust_for_ambient_noise(source, duration=0.3)
            try:
                audio = recognizer.listen(source, timeout=5, phrase_time_limit=5)
            except sr.WaitTimeoutError:
                self.log_signal.emit("[VOICE] Timed out waiting for speech.")
                return
            except Exception as e:
                self.log_signal.emit(f"[ERROR] Microphone access failure: {e}")
                return

        try:
            grammar = '["takeoff", "land", "go", "to", "go to", "move", "origin", "home", "grab", "pickup", "cube", "track", "stop", "emergency", "x", "y", "z", "equals", "negative", "minus", "up", "down", "left", "right", "forward", "back", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "zero", "point", "[unk]"]'

            raw_audio = audio.get_raw_data(convert_rate=16000, convert_width=2)
            rec = vosk.KaldiRecognizer(VOSK_MODEL, 16000, grammar)

            rec.AcceptWaveform(raw_audio)
            result = json.loads(rec.FinalResult())
            spoken = result.get("text", "").lower()

            # Strip [unk] tokens so Ollama only sees valid words
            clean_spoken = " ".join(w for w in spoken.split() if w != "[unk]").strip()

            if not clean_spoken:
                self.log_signal.emit("[VOICE] Unrecognized or background noise.")
                return

            self.log_signal.emit(f"[SPEECH] Heard: \"{clean_spoken}\"")

        except Exception as e:
            self.log_signal.emit(f"[ERROR] Local STT failed: {e}")
            return

        prompt = f"{SYSTEM_PROMPT}\nUser Command: \"{clean_spoken}\"\nJSON:"

        try:
            res = requests.post(OLLAMA_URL, json={
                "model": "llama3.2:3b",
                "prompt": prompt,
                "stream": False,
                "format": "json",
                "keep_alive": -1
            }, timeout=30)

            payload = json.loads(res.json().get("response", "{}"))
            words = clean_spoken.split()

            # Guardrail 0: "grab" or "pickup" always triggers the origin grab sequence
            if any(k in words for k in ["grab", "pickup"]):
                payload = {"behavior": "GRAB", "x": 0.0, "y": 0.0, "z": None}

            # Guardrail 1: coordinate assignments are ALWAYS absolute GOTO, never relative MOVE
            if any(k in words for k in ["equals", "x", "y", "z", "origin", "home"]):
                if payload.get("behavior") == "MOVE":
                    payload["behavior"] = "GOTO"

            # Guardrail 2: on GOTO, force any axis you did NOT speak to None so the drone holds it
            if payload.get("behavior") == "GOTO" and not any(k in words for k in ["origin", "home"]):
                if "x" not in words:
                    payload["x"] = None
                if "y" not in words:
                    payload["y"] = None
                if "z" not in words:
                    payload["z"] = None

            self.command_signal.emit(payload)

        except requests.exceptions.ConnectionError:
            self.log_signal.emit("[HARDWARE FAULT] Ollama server crashed or is not running.")
        except Exception as e:
            self.log_signal.emit(f"[ERROR] LLM parsing failure: {e}")

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.ui = Ui_MainWindow()
        self.ui.setupUi(self)

        self.backend_processes = []
        self.start_background_services()

        self.radar = RadarWidget()
        if hasattr(self.ui, 'verticalLayout'):
            self.ui.verticalLayout.addWidget(self.radar)

            # Real-Time Telemetry Coordinate Label
            self.lbl_position = QLabel("POS | X: 0.00m   Y: 0.00m   Z: 0.00m")
            self.lbl_position.setStyleSheet("color: #00ffff; font-weight: bold; font-family: monospace; font-size: 14px; padding: 5px;")
            self.lbl_position.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.ui.verticalLayout.addWidget(self.lbl_position)

        self.ui.btn_voice.clicked.connect(self.trigger_voice)
        self.ui.btn_takeoff.clicked.connect(lambda: self.send_command({"behavior": "TAKEOFF"}))
        self.ui.btn_land.clicked.connect(lambda: self.send_command({"behavior": "LAND"}))
        self.ui.btn_emergency.clicked.connect(self.emergency_stop)

        if hasattr(self.ui, 'btn_test'):
            self.ui.btn_test.clicked.connect(self.test_connection)

        self.worker = None
        self.last_seen_error = None
        self.last_seen_rfid = None

        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self.check_radio_status)
        self.status_timer.start(100)  # 10Hz for smooth XYZ updates

    def log(self, text: str):
        self.ui.txt_logs.append(text)

    def start_background_services(self):
        self.log("[SYSTEM] Initializing background services...")
        try:
            ollama_proc = subprocess.Popen(
                ["ollama", "serve"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=True
            )
            self.backend_processes.append(ollama_proc)

            uvicorn_cmd = ["uvicorn", "main:app", "--port", "8000"] if getattr(sys, 'frozen', False) else [sys.executable, "-m", "uvicorn", "main:app", "--port", "8000"]
            server_proc = subprocess.Popen(uvicorn_cmd, shell=getattr(sys, 'frozen', False))
            self.backend_processes.append(server_proc)

            self.log("[SYSTEM] Drone server and Ollama started successfully.")
        except Exception as e:
            self.log(f"[SYSTEM ERROR] Could not spawn background services: {e}")

    def check_radio_status(self):
        try:
            res = requests.get(STATUS_URL, timeout=0.5)
            if res.status_code == 200:
                data = res.json()

                if data.get("radio_connected"):
                    self.ui.lbl_status.setText("STATUS: DRONE CONNECTED")
                    self.ui.lbl_status.setStyleSheet("color: #2ea043; font-weight: bold; background-color: transparent;")
                else:
                    self.ui.lbl_status.setText("STATUS: RADIO READY (STANDBY)")
                    self.ui.lbl_status.setStyleSheet("color: #d29922; font-weight: bold; background-color: transparent;")

                self.ui.lbl_fsm.setText(f"FSM: {data.get('fsm_state', 'UNKNOWN')}")

                # Render Real-Time Coordinates
                pos = data.get("position", {})
                if hasattr(self, 'lbl_position') and pos:
                    self.lbl_position.setText(f"POS | X: {pos.get('x', 0.0):.2f}m   Y: {pos.get('y', 0.0):.2f}m   Z: {pos.get('z', 0.0):.2f}m")

                if hasattr(self.ui, 'lbl_nfc'):
                    rfid = data.get("rfid_tag")
                    if rfid and rfid != "null":
                        if rfid != self.last_seen_rfid:
                            self.log(f"[NFC SCANNER] Tag detected: {rfid}")
                            self.last_seen_rfid = rfid

                        if "red cube" in rfid.lower():
                            self.ui.lbl_nfc.setText("RED CUBE FOUND!")
                            self.ui.lbl_nfc.setStyleSheet("color: white; background-color: red; font-weight: bold; border-radius: 4px;")
                        else:
                            self.ui.lbl_nfc.setText(f"SCANNED: {rfid}")
                            self.ui.lbl_nfc.setStyleSheet("color: #9d68d3; font-weight: bold;")
                    else:
                        self.ui.lbl_nfc.setText("NFC: SCANNING...")
                        self.ui.lbl_nfc.setStyleSheet("color: gray; background-color: transparent;")
                        self.last_seen_rfid = None

                if hasattr(self.ui, 'lbl_ai_detect'):
                    ai_conf = data.get("ai_confidence", 0.0)
                    if ai_conf > 0.6:
                        self.ui.lbl_ai_detect.setText(f"Object Detected: {int(ai_conf * 100)}%")
                        self.ui.lbl_ai_detect.setStyleSheet("color: red; font-weight: bold;")
                    else:
                        self.ui.lbl_ai_detect.setText("Camera: Scanning...")
                        self.ui.lbl_ai_detect.setStyleSheet("color: gray;")

                box = data.get("target_box")
                self.radar.update_target(box)

                error_msg = data.get("latest_error")
                if error_msg and error_msg != self.last_seen_error:
                    self.log(f"[HARDWARE FAULT] {error_msg}")
                    self.last_seen_error = error_msg

        except requests.exceptions.RequestException:
            self.ui.lbl_status.setText("STATUS: SERVER OFFLINE")
            self.ui.lbl_status.setStyleSheet("color: #da3633; font-weight: bold; background-color: transparent;")
            self.ui.lbl_fsm.setText("FSM: DISCONNECTED")
            if hasattr(self.ui, 'lbl_nfc'):
                self.ui.lbl_nfc.setText("NFC: OFFLINE")

    def test_connection(self):
        self.log("[SYSTEM] Pinging drone hardware...")
        try:
            res = requests.get(TEST_URL, timeout=3)
            data = res.json()
            status_map = {"SUCCESS": "[SUCCESS]", "WARNING": "[WARNING]"}
            self.log(f"{status_map.get(data['status'], '[HARDWARE FAULT]')} {data['message']}")
        except requests.exceptions.RequestException:
            self.log("[NET ERROR] Could not reach the background FastAPI server.")

    def trigger_voice(self):
        self.worker = VoiceWorker()
        self.worker.log_signal.connect(self.log)
        self.worker.command_signal.connect(self.handle_parsed_command)
        self.worker.start()

    def handle_parsed_command(self, payload: dict):
        if payload.get("behavior"):
            self.log(f"[AGENT] Parsed: {payload.get('behavior')}")
            self.send_command(payload)
        else:
            self.log("[AGENT] No actionable behavior detected.")

    def send_command(self, payload: dict):
        try:
            res = requests.post(SERVER_URL, json=payload, timeout=3)
            for msg in res.json().get("updates", []):
                self.log(f"[SERVER] {msg}")
        except Exception as e:
            self.log(f"[NET ERROR] Drone server unreachable: {e}")

    def emergency_stop(self):
        self.log("[!!!] EMERGENCY STOP INITIATED")
        try:
            res = requests.post(SERVER_URL, json={"behavior": "LAND"}, timeout=1.5)
            if res.status_code == 200:
                self.log("[!!!] EMERGENCY LAND COMMAND ACCEPTED BY SERVER")
            else:
                self.log(f"[CRITICAL] Server rejected emergency stop: {res.status_code}")
        except Exception as e:
            self.log(f"[CRITICAL] Server unresponsive to Emergency Stop: {e}")

    def closeEvent(self, event):
        self.log("[SYSTEM] Shutting down services...")
        for proc in self.backend_processes:
            proc.terminate()
        event.accept()

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())