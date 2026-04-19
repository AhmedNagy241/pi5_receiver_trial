#!/usr/bin/env python3
"""
=============================================================
  pi5_receiver.py   (runs on the Raspberry Pi 5)
  - Receives frames from Station via UDP on UDP_PORT
  - Routes:
        COM3:<payload>  -> motors Nano serial
        COM4:<payload>  -> gripper Nano serial
        SYS:RESTART     -> restart this service
        SYS:REBOOT      -> full Pi reboot
  - Auto-detects which /dev/tty* belongs to which device by
    probing for each device's banner:
        "Motors Nano ready"
        "Gripper Nano ready"
        "Sensors ESP32-S3 ready"   (also matches any "SENSOR:" line)
  - Forwards SENSOR: lines from the ESP32-S3 sensor hub to
    Station via UDP on SENSOR_UDP_PORT (dedicated thread).
=============================================================
"""

import socket
import serial
import serial.tools.list_ports
import threading
import queue
import time
import os
import sys
import subprocess

# =============================================================
#  CONFIG — EDIT THESE FOR YOUR NETWORK
# =============================================================
STATION_IP       = "192.168.2.2"   # your laptop's LAN IP — REQUIRED
UDP_PORT         = 65432
SENSOR_UDP_PORT  = 65433
LISTEN_IP        = "0.0.0.0"
BAUD_RATE        = 9600
DETECT_TIMEOUT_S = 5.0                # how long to wait for each device's banner
# =============================================================

# =============================================================
#   SERIAL AUTO-DETECTION
#   Each device prints a banner on Serial.begin() in its firmware:
#       "Motors Nano ready"
#       "Gripper Nano ready"
#       "Sensors ESP32-S3 ready"
#   We probe every ttyUSB / ttyACM port and match by banner.
#
#   Note on the ESP32-S3: its native USB-CDC doesn't reset the
#   chip when a host opens the port the way the Nano's FTDI does.
#   So the ESP may ALREADY be mid-stream ("SENSOR:..." lines) when
#   we probe. We also match on "SENSOR:" as a fallback in case we
#   probe between two banner prints.
# =============================================================
def detect_devices():
    motors_port  = None
    gripper_port = None
    esp_port     = None

    candidates = []
    for p in serial.tools.list_ports.comports():
        if "ttyUSB" in p.device or "ttyACM" in p.device:
            candidates.append(p.device)

    print(f"Probing serial ports: {candidates}")
    for dev in candidates:
        try:
            # Probe at 9600; USB-CDC (the ESP) ignores baud, Nanos need 9600.
            s = serial.Serial(dev, BAUD_RATE, timeout=0.2)
            time.sleep(2.5)  # Nano resets on serial open — wait for banner
            deadline = time.time() + DETECT_TIMEOUT_S
            banner = ""
            matched = None
            while time.time() < deadline:
                line = s.readline().decode("utf-8", errors="ignore").strip()
                if line:
                    banner += line + " | "
                    if "Motors Nano" in line:
                        matched = "motors"
                        motors_port = dev
                        print(f"  {dev} -> MOTORS (banner: {line})")
                        break
                    if "Gripper Nano" in line:
                        matched = "gripper"
                        gripper_port = dev
                        print(f"  {dev} -> GRIPPER (banner: {line})")
                        break
                    if "Sensors ESP32-S3" in line or line.startswith("SENSOR:"):
                        matched = "esp"
                        esp_port = dev
                        print(f"  {dev} -> ESP32-S3 SENSORS (line: {line})")
                        break
            if matched is None and banner == "":
                print(f"  {dev} -> silent (unknown device, ignored)")
            elif matched is None:
                print(f"  {dev} -> unknown banner, ignored: {banner}")
            s.close()
        except Exception as e:
            print(f"  {dev} -> open failed: {e}")

    return motors_port, gripper_port, esp_port

motors_port, gripper_port, esp_port = detect_devices()

def open_serial(port):
    if port is None:
        return None
    try:
        return serial.Serial(port, BAUD_RATE, timeout=0.1)
    except Exception as e:
        print(f"Reopen {port} failed: {e}")
        return None

arduino_motors  = open_serial(motors_port)
arduino_gripper = open_serial(gripper_port)
esp_sensors     = open_serial(esp_port)

if arduino_motors:
    print(f"Motors Nano  open on {motors_port}")
else:
    print("Motors Nano  NOT FOUND — motor frames will be dropped")

if arduino_gripper:
    print(f"Gripper Nano open on {gripper_port}")
else:
    print("Gripper Nano NOT FOUND — gripper frames will be dropped")

if esp_sensors:
    print(f"ESP32-S3 sensors open on {esp_port}")
else:
    print("ESP32-S3 sensors NOT FOUND — no sensor data will be forwarded")

# =============================================================
#   QUEUES + WRITER THREADS
# =============================================================
motors_queue  = queue.Queue()
gripper_queue = queue.Queue()

sensor_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

def motors_writer():
    global arduino_motors
    print("Motors writer thread started")
    while True:
        if arduino_motors is not None:
            while not motors_queue.empty():
                try:
                    payload = motors_queue.get_nowait()
                    arduino_motors.write((payload.strip() + "\n").encode())
                    print(f"  -> Motors: {payload}")

                except Exception as e:
                    print(f"Motors write error: {e} — closing port, will retry")
                    try: arduino_motors.close()
                    except: pass
                    arduino_motors = None
        else:
            # drain queue so it doesn't grow unbounded
            while not motors_queue.empty():
                motors_queue.get_nowait()
            time.sleep(0.5)
            # try to re-detect and reopen
            if motors_port:
                arduino_motors = open_serial(motors_port)
        time.sleep(0.005)

def gripper_writer_and_reader():
    global arduino_gripper
    print(f"Gripper thread started -> sensors to {STATION_IP}:{SENSOR_UDP_PORT}")
    while True:
        if arduino_gripper is not None:
            while not gripper_queue.empty():
                try:
                    payload = gripper_queue.get_nowait()
                    arduino_gripper.write((payload.strip() + "\n").encode())
                    print(f"  -> Gripper: {payload}")
                except Exception as e:
                    print(f"Gripper write error: {e}")
                    try: arduino_gripper.close()
                    except: pass
                    arduino_gripper = None
                    continue
            try:
                line = arduino_gripper.readline().decode("utf-8", errors="ignore").strip()
                if line:
                    if line.startswith("SENSOR:"):
                        sensor_sock.sendto(line.encode(), (STATION_IP, SENSOR_UDP_PORT))
                    else:
                        print(f"Gripper Nano: {line}")
            except Exception as e:
                print(f"Gripper read error: {e}")
                try: arduino_gripper.close()
                except: pass
                arduino_gripper = None
        else:
            while not gripper_queue.empty():
                gripper_queue.get_nowait()
            time.sleep(0.5)
            if gripper_port:
                arduino_gripper = open_serial(gripper_port)

def esp_sensor_reader():
    """Reads SENSOR: lines from the ESP32-S3 over USB-serial and forwards
    them to the Station via UDP. This is the primary sensor path now that
    the sensor hub has its own MCU.
    """
    global esp_sensors
    print(f"ESP sensor thread started -> forwarding to {STATION_IP}:{SENSOR_UDP_PORT}")
    while True:
        if esp_sensors is not None:
            try:
                line = esp_sensors.readline().decode("utf-8", errors="ignore").strip()
                if line:
                    if line.startswith("SENSOR:"):
                        sensor_sock.sendto(line.encode(), (STATION_IP, SENSOR_UDP_PORT))
                    else:
                        # boot banners, debug prints, etc.
                        print(f"ESP: {line}")
            except Exception as e:
                print(f"ESP read error: {e} — closing port, will retry")
                try: esp_sensors.close()
                except: pass
                esp_sensors = None
        else:
            time.sleep(0.5)
            if esp_port:
                esp_sensors = open_serial(esp_port)

threading.Thread(target=motors_writer,             daemon=True).start()
threading.Thread(target=gripper_writer_and_reader, daemon=True).start()
threading.Thread(target=esp_sensor_reader,         daemon=True).start()

# =============================================================
#   SYSTEM HANDLERS
# =============================================================
def handle_sys(payload: str):
    cmd = payload.strip().upper()
    if cmd == "RESTART":
        print("!! SYS:RESTART received — exiting so systemd restarts me")
        # systemd's Restart=always will bring us back up
        try:
            if arduino_motors:  arduino_motors.close()
        except Exception: pass
        try:
            if arduino_gripper: arduino_gripper.close()
        except Exception: pass
        try:
            if esp_sensors: esp_sensors.close()
        except Exception: pass
        try:
            sock.close()
            sensor_sock.close()
        except Exception: pass
        # give the OS a moment to release resources
        time.sleep(0.5)
        # replace this process with a fresh run of the same script
        os.execv(sys.executable, [sys.executable] + sys.argv)

    elif cmd == "REBOOT":
        print("!! SYS:REBOOT received — rebooting Pi in 2s")
        # run in a thread so we can still reply / flush
        def _do_reboot():
            time.sleep(2)
            subprocess.run(["sudo", "/sbin/reboot"])
        threading.Thread(target=_do_reboot, daemon=True).start()
    else:
        print(f"Unknown SYS command: {payload}")

# =============================================================
#   ROUTER
# =============================================================
def route(msg: str):
    head, sep, payload = msg.partition(":")
    if not sep:
        return

    if   head == "COM3": motors_queue.put(payload)
    elif head == "COM4": gripper_queue.put(payload)
    elif head == "SYS":  handle_sys(payload)
    else:                print(f"Unknown target '{head}' in: '{msg}'")

# =============================================================
#   UDP LISTENER
# =============================================================
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    sock.bind((LISTEN_IP, UDP_PORT))
    print(f"Listening on UDP port {UDP_PORT}...")
    print("-" * 50)
except OSError as e:
    print(f"ERROR: Cannot bind UDP {UDP_PORT}: {e}")
    sys.exit(1)

try:
    while True:
        data, addr = sock.recvfrom(1024)
        msg = data.decode(errors="ignore").strip()
        print(f"RX from {addr}: {msg!r}")
        if msg:
            route(msg)
        
except KeyboardInterrupt:
    print("\nPi receiver stopped.")
finally:
    if arduino_motors:  arduino_motors.close()
    if arduino_gripper: arduino_gripper.close()
    if esp_sensors:     esp_sensors.close()
    sock.close()
    sensor_sock.close()
