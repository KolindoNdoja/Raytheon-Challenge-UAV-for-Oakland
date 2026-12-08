import json
import os
import socket
import threading
import time

import uvicorn
from fastapi import BackgroundTasks, FastAPI
from pydantic import BaseModel
import keyboard

import cflib.crtp
from cflib.crazyflie import Crazyflie
from cflib.crazyflie.syncCrazyflie import SyncCrazyflie
from cflib.positioning.position_hl_commander import PositionHlCommander
from cflib.crazyflie.log import LogConfig

URI = 'radio://0/80/2M/E7E7E7E705'
ESP32_CMD_PORT = 5006

# Lighthouse origin coordinates (calibrated in cfclient)
ORIGIN_X = 0.0
ORIGIN_Y = 0.0
HOVER_Z  = 0.5

app = FastAPI()
cflib.crtp.init_drivers()

esp32_ip = None  # Auto-learned from the first incoming ESP32 UDP packet

mission_state = {
    "behavior": "IDLE",
    "x": 0.0,
    "y": 0.0,
    "z": 0.0
}

drone_status = {
    "radio_connected": False,
    "fsm_state": "STAND BY",
    "latest_error": None,
    "ai_confidence": 0.0,
    "target_box": None,
    "rfid_tag": None,
    "position": {"x": 0.0, "y": 0.0, "z": 0.0}
}

def position_callback(timestamp, data, logconf):
    drone_status["position"]["x"] = data['stateEstimate.x']
    drone_status["position"]["y"] = data['stateEstimate.y']
    drone_status["position"]["z"] = data['stateEstimate.z']

def read_camera_wifi():
    """Listens on all adapters (0.0.0.0) to catch the Windows Hotspot telemetry."""
    global esp32_ip
    udp_ip = "0.0.0.0"
    udp_port = 5005

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((udp_ip, udp_port))
    # Increased timeout to 2.0s to prevent UI flickering if a Wi-Fi packet drops
    sock.settimeout(2.0)

    print(f"\n[SYSTEM] Listening for ESP32 Wi-Fi telemetry on port {udp_port}...")

    while True:
        try:
            data, addr = sock.recvfrom(4096)
            esp32_ip = addr[0]  # Remember the XIAO's IP for outgoing motor commands
            line = data.decode('utf-8', errors='ignore').strip()

            if line.startswith('{'):
                try:
                    payload = json.loads(line)

                    # 1. Handle NFC Tag (only overwrite when the key is present)
                    if "rfid_tag" in payload:
                        drone_status["rfid_tag"] = payload.get("rfid_tag")

                    # 2. Handle Camera Boxes (only overwrite when the key is present)
                    if "boxes" in payload:
                        boxes = payload.get("boxes", [])
                        if len(boxes) > 0:
                            # Extract score (index 4) and coordinates (indices 0-3)
                            score = float(boxes[0][4]) / 100.0
                            drone_status["ai_confidence"] = score
                            drone_status["target_box"] = boxes[0][0:4]
                        else:
                            drone_status["ai_confidence"] = 0.0
                            drone_status["target_box"] = None

                except (json.JSONDecodeError, IndexError, ValueError):
                    pass

        except socket.timeout:
            # Clear stale camera boxes on timeout, but keep rfid_tag latched until 'r' clears it
            drone_status["ai_confidence"] = 0.0
            drone_status["target_box"] = None
        except Exception:
            time.sleep(1)

threading.Thread(target=read_camera_wifi, daemon=True).start()

class MissionCommand(BaseModel):
    behavior: str | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None

def send_motor_cmd(cmd: str, quiet: bool = False):
    if not esp32_ip:
        if not quiet:
            print("[MOTOR] Cannot send command yet — waiting for first UDP packet from ESP32.")
        return
    try:
        tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx_sock.sendto(cmd.encode("utf-8"), (esp32_ip, ESP32_CMD_PORT))
        tx_sock.close()
        if not quiet:
            print(f"[MOTOR] Sent '{cmd}' to ESP32 ({esp32_ip}:{ESP32_CMD_PORT})")
    except Exception as e:
        print(f"[MOTOR] UDP send error: {e}")

def motor_hold_loop():
    """Sends continuous hold packets while 'f' or 'r' is held, and 's' on release."""
    active_cmd = None
    while True:
        if keyboard.is_pressed('f'):
            send_motor_cmd('f', quiet=(active_cmd == 'f'))
            active_cmd = 'f'
        elif keyboard.is_pressed('r'):
            send_motor_cmd('r', quiet=(active_cmd == 'r'))
            active_cmd = 'r'
        else:
            if active_cmd is not None:
                send_motor_cmd('s')
                active_cmd = None
        time.sleep(0.08)  # 80 ms heartbeat

threading.Thread(target=motor_hold_loop, daemon=True).start()

def force_land():
    print("\n[!!!] MANUAL OVERRIDE: Spacebar pressed. Landing sequence initiated...")
    mission_state["behavior"] = "LAND"

def emergency_kill():
    print("\n[!!!] EMERGENCY KILL: Escape pressed. Terminating process...")
    os._exit(1)

keyboard.add_hotkey('space', force_land)
keyboard.add_hotkey('esc', emergency_kill)

def flight_sequence():
    print(f"\n[DRONE] Connecting to {URI}...")
    drone_status["fsm_state"] = "CONNECTING..."
    drone_status["latest_error"] = None
    log_pos = None

    try:
        with SyncCrazyflie(URI, cf=Crazyflie(rw_cache='./cache')) as scf:
            drone_status["radio_connected"] = True
            drone_status["fsm_state"] = "TAKEOFF"
            print("[DRONE] Connected! Resetting Kalman estimation...")

            # scf.cf.param_set_value("postCtlPid.thrustBase", 34000)

            scf.cf.param.set_value('kalman.resetEstimation', '1')
            time.sleep(0.1)
            scf.cf.param.set_value('kalman.resetEstimation', '0')

            # Start Lighthouse Telemetry Logging BEFORE PositionHlCommander
            log_pos = LogConfig(name='Position', period_in_ms=100)
            log_pos.add_variable('stateEstimate.x', 'float')
            log_pos.add_variable('stateEstimate.y', 'float')
            log_pos.add_variable('stateEstimate.z', 'float')
            scf.cf.log.add_config(log_pos)
            log_pos.data_received_cb.add_callback(position_callback)
            log_pos.start()

            # Wait for Lighthouse + Kalman to lock onto real global coordinates
            time.sleep(1.5)
            start_x = drone_status["position"]["x"]
            start_y = drone_status["position"]["y"]
            start_z = drone_status["position"]["z"]
            print(f"[DRONE] Lighthouse start position locked: ({start_x:.2f}, {start_y:.2f}, {start_z:.2f})")

            scf.cf.supervisor.send_arming_request(True)
            time.sleep(0.5)

            with PositionHlCommander(scf, x=start_x, y=start_y, z=start_z, default_height=HOVER_Z) as pc:
                while mission_state["behavior"] in ["TAKEOFF", "GOTO", "TRACK", "GRAB"]:

                    if mission_state["behavior"] == "GOTO":
                        # Sync internal tracker with real Lighthouse position
                        pc._x = drone_status["position"]["x"]
                        pc._y = drone_status["position"]["y"]
                        pc._z = drone_status["position"]["z"]
                        pc.go_to(mission_state["x"], mission_state["y"], mission_state["z"], velocity=0.2)
                        mission_state["behavior"] = "TAKEOFF"

                    elif mission_state["behavior"] == "GRAB":
                        drone_status["fsm_state"] = "GRAB SEQUENCE"
                        pc._x = drone_status["position"]["x"]
                        pc._y = drone_status["position"]["y"]
                        pc._z = drone_status["position"]["z"]

                        # 1. Fly horizontally to Lighthouse origin at safe hover height
                        pc.go_to(ORIGIN_X, ORIGIN_Y, HOVER_Z, velocity=0.25)
                        if mission_state["behavior"] != "GRAB":
                            continue
                        time.sleep(0.5)

                        # 2. Land all the way down onto the legs over the cube (NFC auto-grabs on Arduino)
                        drone_status["fsm_state"] = "LANDING ON CUBE"
                        pc.land(velocity=0.15)
                        mission_state["behavior"] = "LAND"

                    elif mission_state["behavior"] == "TRACK":
                        box = drone_status["target_box"]
                        target_z = max(0.10, mission_state["z"])
                        if box:
                            err_x = 120 - box[0]
                            err_y = 120 - box[1]
                            Kp = 0.003
                            vx = err_y * Kp
                            vy = err_x * Kp
                            scf.cf.commander.send_hover_setpoint(vx, vy, 0, target_z)
                        else:
                            scf.cf.commander.send_hover_setpoint(0.0, 0.0, 0, target_z)

                    time.sleep(0.05)

                drone_status["fsm_state"] = "LANDING"
            scf.cf.supervisor.send_arming_request(False)

    except Exception as e:
        drone_status["latest_error"] = str(e)
    finally:
        if log_pos:
            try:
                log_pos.stop()
            except Exception:
                pass
        drone_status["radio_connected"] = False
        drone_status["fsm_state"] = "STAND BY"
        mission_state["behavior"] = "IDLE"
        print("[DRONE] Disconnected.")

@app.get("/api/status")
async def get_status():
    return drone_status

@app.get("/api/test_link")
async def test_radio_link():
    address_int = int(URI.split('/')[-1], 16)
    available = cflib.crtp.scan_interfaces(address_int)
    found_uris = [interface[0] for interface in available]
    if URI in found_uris:
        return {"status": "SUCCESS", "message": f"Drone detected at {URI}!"}
    return {"status": "FAIL", "message": "No drone detected."}

@app.post("/api/mission")
async def handle_mission_command(cmd: MissionCommand, background_tasks: BackgroundTasks):
    if cmd.behavior == "TAKEOFF":
        mission_state["behavior"] = "TAKEOFF"
        mission_state["x"] = drone_status["position"]["x"]
        mission_state["y"] = drone_status["position"]["y"]
        mission_state["z"] = HOVER_Z
        background_tasks.add_task(flight_sequence)

    elif cmd.behavior == "GOTO":
        # Keep current position for any axis not specified
        cur_x = drone_status["position"]["x"]
        cur_y = drone_status["position"]["y"]
        cur_z = mission_state["z"] if mission_state["z"] > 0 else drone_status["position"]["z"]

        mission_state["x"] = cmd.x if cmd.x is not None else cur_x
        mission_state["y"] = cmd.y if cmd.y is not None else cur_y
        target_z = cmd.z if cmd.z is not None else cur_z
        mission_state["z"] = max(0.10, target_z)  # Safety floor at 10cm
        mission_state["behavior"] = "GOTO"

    elif cmd.behavior == "MOVE":
        # Relative nudge (up/down/left/right/forward/back) from current position
        cur_x = drone_status["position"]["x"]
        cur_y = drone_status["position"]["y"]
        cur_z = mission_state["z"] if mission_state["z"] > 0 else drone_status["position"]["z"]

        mission_state["x"] = cur_x + (cmd.x or 0.0)
        mission_state["y"] = cur_y + (cmd.y or 0.0)
        mission_state["z"] = max(0.10, cur_z + (cmd.z or 0.0))  # Safety floor at 10cm
        mission_state["behavior"] = "GOTO"

    elif cmd.behavior == "GRAB":
        mission_state["x"] = ORIGIN_X
        mission_state["y"] = ORIGIN_Y
        mission_state["z"] = 0.0
        mission_state["behavior"] = "GRAB"

    elif cmd.behavior in ["TRACK", "LAND"]:
        mission_state["behavior"] = cmd.behavior

    return {
        "status": "success",
        "updates": [
            f"Command: {cmd.behavior} -> Target (x={mission_state['x']:.2f}, y={mission_state['y']:.2f}, z={mission_state['z']:.2f})"
        ]
    }

if __name__ == "__main__":
    print("[SYSTEM] Starting Drone Backend Server...")
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")