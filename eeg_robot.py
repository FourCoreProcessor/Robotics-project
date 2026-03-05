#!/usr/bin/env python3
import rclpy
import tkinter as tk
from tkinter import ttk
import numpy as np
import cv2
import os
import threading
import pyrealsense2 as rs
import time
import minimalmodbus
import serial
from PIL import Image, ImageTk
import math
# ==============================
# EEG IMPORTS
# ==============================
import joblib
from scipy.signal import butter, filtfilt
from brainflow.board_shim import BoardShim, BrainFlowInputParams, BoardIds
# ==============================
# Robot Configuration
# ==============================
ROBOT_ID = "dsr01"
ROBOT_MODEL = "a0509"
import DR_init
DR_init.__dsr__id = ROBOT_ID
DR_init.__dsr__model = ROBOT_MODEL


# ==============================
# EEG CONFIG (30 seconds)
# ==============================
FS = 250
WINDOW_SIZE = 7500
STEP_SIZE = 375   # 30 sec × 250 Hz

model = joblib.load("rf_csp_model.pkl")
scaler = joblib.load("rf_csp_scaler.pkl")
csp = joblib.load("rf_csp_transform.pkl")

def bandpass_filter(data, low=8, high=30, fs=250, order=4):
    nyq = 0.5 * fs
    b, a = butter(order, [low/nyq, high/nyq], btype='band')
    return filtfilt(b, a, data, axis=0)

def create_windows(data, window_size=750, step=375):
    windows = []
    for start in range(0, len(data) - window_size +1, step):
        windows.append(data[start:start+window_size])
    return windows

def predict_eeg(eeg_data):

    # Normalize (same as training)
    eeg_data = (eeg_data - eeg_data.mean(axis=0)) / eeg_data.std(axis=0)

    # Bandpass filter
    eeg_data = bandpass_filter(eeg_data)

    # Create sliding windows (3 sec with overlap)
    windows = create_windows(eeg_data, WINDOW_SIZE, STEP_SIZE)

    if len(windows) == 0:
        print("❌ Not enough data for windowing")
        return None

    windows = np.array(windows)             # (n_windows, 750, 8)
    windows = np.transpose(windows, (0, 2, 1))  # (n_windows, 8, 750)

    # CSP transform
    X_csp = csp.transform(windows)

    # Scale
    X_scaled = scaler.transform(X_csp)

    # Predict all windows
    preds = model.predict(X_scaled)

    # Majority vote
    final_pred = np.bincount(preds).argmax()

    print("Window predictions:", preds)
    print("Final decision:", final_pred)

    return final_pred
def init_eeg_board():
    params = BrainFlowInputParams()
    params.serial_port = "/dev/ttyUSB1"  # change if Windows
    board = BoardShim(BoardIds.CYTON_BOARD.value, params)
    board.prepare_session()
    board.start_stream()
    print("🧠 EEG streaming started (30s window)")
    return board

# ==============================
# DH GRIPPER DRIVER
# ==============================
class DHGripperUSB:
    def __init__(self, port="/dev/ttyUSB0", slave_id=1):
        try:
            self.gripper = minimalmodbus.Instrument(port, slave_id)
            self.gripper.serial.baudrate = 115200
            self.gripper.serial.bytesize = 8
            self.gripper.serial.parity = serial.PARITY_NONE
            self.gripper.serial.stopbits = 1
            self.gripper.serial.timeout = 0.5
            self.gripper.mode = minimalmodbus.MODE_RTU
            self.gripper.clear_buffers_before_each_transaction = True
            self.connected = True
            print(f"✅ Gripper connected on {port}")
        except Exception as e:
            print(f"❌ Gripper connection failed: {e}")
            self.connected = False

    def initialize(self):
        if not self.connected: return
        try:
            print("🔧 Initializing gripper...")
            self.gripper.write_register(0x0100, 1, functioncode=6)
            time.sleep(2.0)
            self.gripper.write_register(0x0101, 50, functioncode=6)  # Force
            self.gripper.write_register(0x0102, 80, functioncode=6)  # Speed
            print("✅ Gripper initialized")
        except Exception as e:
            print(f"⚠️ Initialization failed: {e}")

    def move_to(self, position):
        if not self.connected: return
        try:
            val = int(max(0, min(1000, position)))
            self.gripper.write_register(0x0103, val, functioncode=6)
        except minimalmodbus.SlaveReportedException:
            print("❌ Slave failure - retrying init...")
            self.initialize()
        except Exception as e:
            print(f"⚠️ Move error: {e}")

    def open(self): self.move_to(1000)
    def close(self): self.move_to(0)

# ==============================
# Fixed Poses
# ==============================
SEARCH_POSX = [180, -1.5, 91.34, -0.01, 90.16, -0.09]  # Cartesian search pose
REST_JOINTS = [-0.00, -1.38, 91.33, -0.01, 90.11, 0.00]  # Safe rest joints

# ==============================
# RealSense Setup
# ==============================
pipeline = rs.pipeline()
config = rs.config()
config.enable_stream(rs.stream.color, 640, 480, rs.format.bgr8, 30)
config.enable_stream(rs.stream.depth, 640, 480, rs.format.z16, 30)
pipeline.start(config)
latest_frame = None
latest_depth_frame = None
frame_lock = threading.Lock()
camera_running = True

def camera_thread():
    global latest_frame, latest_depth_frame
    while camera_running:
        frames = pipeline.wait_for_frames()
        color_frame = frames.get_color_frame()
        depth_frame = frames.get_depth_frame()
        if color_frame and depth_frame:
            with frame_lock:
                latest_frame = np.asanyarray(color_frame.get_data())
                latest_depth_frame = depth_frame

# ==============================
# Cube Detection
# ==============================
def find_colored_cube(color_frame, depth_frame, target_color):
    if color_frame is None or depth_frame is None:
        return None

    hsv = cv2.cvtColor(color_frame, cv2.COLOR_BGR2HSV)
    kernel = np.ones((5, 5), np.uint8)

    if target_color.upper() == "RED":
        mask = (
            cv2.inRange(hsv, (0, 120, 70), (10, 255, 255)) +
            cv2.inRange(hsv, (170, 120, 70), (180, 255, 255))
        )
        color_name = "RED"
    elif target_color.upper() == "GREEN":
        mask = cv2.inRange(hsv, (35, 100, 100), (85, 255, 255))
        color_name = "GREEN"
    else:
        raise ValueError("target_color must be 'RED' or 'GREEN'")

    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    
    best = None
    best_area = 0

    for cnt in contours:
        area = cv2.contourArea(cnt)
        if area < 1200:
            continue

        x, y, w, h = cv2.boundingRect(cnt)
        
        margin = 0.25
        x1 = int(x + w * margin)
        x2 = int(x + w * (1 - margin))
        y1 = int(y + h * margin)
        y2 = int(y + h * (1 - margin))

        depths = []
        for i in range(x1, x2):
            for j in range(y1, y2):
                if mask[j, i] != 0:
                    d = depth_frame.get_distance(i, j)
                    if 0.15 < d < 1.5:
                        depths.append(d)

        if len(depths) < 80:
            continue

        depth_median = np.median(depths)
        depth_std = np.std(depths)

        if depth_std > 0.015:
            continue

        cx = x + w // 2
        cy = y + h // 2

        intr = depth_frame.profile.as_video_stream_profile().intrinsics
        X, Y, Z = rs.rs2_deproject_pixel_to_point(intr, [cx, cy], depth_median)

        if area > best_area:
            best = (color_name, X, Y, -Z, cx, cy)  # Added cx,cy for drawing
            best_area = area

    return best

# ==============================
# GUI Class
# ==============================
class CubeVisionGUI:
    def __init__(self, root, api):
        self.root = root
        self.root.title("Banana Vision Control")
        self.movel = api["movel"]
        self.movej = api["movej"]
        self.posj = api["posj"]
        self.get_current_posx = api["get_current_posx"]
        self.get_current_posj = api["get_current_posj"]
        self.base = api["DR_BASE"]
        self.abs_mode = api["DR_MV_MOD_ABS"]
        self.dh_gripper = DHGripperUSB()
        threading.Thread(target=self.dh_gripper.initialize, daemon=True).start()
        self.is_moving = False
        self.target_color = None
        self.depth_triggered = False
        self.vertical_orientation = [-180, 0, 0]  # TODO: Tune to make gripper point down
        self.cam_label = tk.Label(self.root)
        self.cam_label.pack(padx=10, pady=10)
        self.cart_labels = []
        self.joint_labels = []
        self.state = "WAIT_EEG"
        self.build_gui()
        self.update_camera()
        self.update_display()   
    def build_gui(self):
        bf = tk.Frame(self.root)
        bf.pack(pady=5)
        tk.Button(bf, text="🔍 SEARCH", width=14, command=self.go_search).pack(side=tk.LEFT, padx=5)
        tk.Button(bf, text="✊ GRIP TEST", width=14, command=self.manual_grip, fg="blue").pack(side=tk.LEFT, padx=5)
        tk.Button(bf, text="💤 REST", width=14, command=self.go_rest, fg="red").pack(side=tk.LEFT, padx=5)

        pf = tk.LabelFrame(self.root, text="Cartesian Position")
        pf.pack(padx=10, pady=5)
        for i, name in enumerate(["X", "Y", "Z", "RX", "RY", "RZ"]):
            tk.Label(pf, text=name).grid(row=0, column=i)
            lbl = tk.Label(pf, text="0.00", width=10)
            lbl.grid(row=1, column=i)
            self.cart_labels.append(lbl)

        jf = tk.LabelFrame(self.root, text="Joint Position")
        jf.pack(padx=10, pady=5)
        for i in range(6):
            tk.Label(jf, text=f"J{i+1}").grid(row=i, column=0)
            lbl = tk.Label(jf, text="0.00", width=8)
            lbl.grid(row=i, column=1)
            self.joint_labels.append(lbl)

    def update_color(self, *args):
        self.target_color = self.color_var.get()

    def go_search(self):
        if self.is_moving: return "bye"
        self.is_moving = True
        def task():
            try:
                self.movej(SEARCH_POSX, vel=15, acc=10)
                tcp = self.get_current_posx()[0]
                print(f"TCP: {tcp[0]}, {tcp[1]}, {tcp[2]}")
                self.dh_gripper.open()
            except Exception as e:
                print(f"❌ Search error: {e}")
            finally:
                self.is_moving = False
        threading.Thread(target=task, daemon=True).start()

    def manual_grip(self):
        def task():
            self.dh_gripper.close()
            time.sleep(1.5)
            self.dh_gripper.open()
        threading.Thread(target=task, daemon=True).start()

    def go_rest(self):
        if self.is_moving: return
        self.is_moving = True
        def task():
            try:
                self.dh_gripper.open()
                self.movej(self.posj(*REST_JOINTS), vel=15, acc=10)
            except Exception as e:
                print(f"❌ Rest error: {e}")
            finally:
                self.is_moving = False
        threading.Thread(target=task, daemon=True).start()                

    def update_camera(self):
        if self.state != "TRACK":
            self.root.after(30, self.update_camera)
            return
        with frame_lock:
            frame = latest_frame.copy() if latest_frame is not None else None
            depth_f = latest_depth_frame

        if frame is not None and depth_f is not None:
            cube = find_colored_cube(frame, depth_f, self.target_color)
            if cube:
                color, X, Y, Z, cx, cy = cube
                cv2.circle(frame, (cx, cy), 5, (0, 255, 0), -1)  # Draw center
                cv2.putText(frame, f"{color} @ {Z:.2f}m @ {Y:.2f}@{X:.2f}", (20, 40), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 255), 2)
                if not self.is_moving:
                    self.is_moving = True

                    def task():
                        try:
                            tcp = self.get_current_posx()[0]
                            # Step 1: Align X
                            x_aligned = self.align_camera_x(X,tcp)
                            # Step 2: Only if X aligned → align Y
                            if x_aligned:
                                tcp = self.get_current_posx()[0]
                                y_aligned = self.align_camera_y(Y,tcp)
                            if y_aligned:
                                tcp = self.get_current_posx()[0]
                                self.movel([tcp[0] - 30,tcp[1] + 70,tcp[2] - 230,tcp[3],tcp[4],tcp[5]], v=[10,10], a=[10,10])
                                tcp = self.get_current_posx()[0]
                                self.dh_gripper.open()
                                self.movel([tcp[0],tcp[1],tcp[2]-20,tcp[3],tcp[4],tcp[5]],v=[10,10],a=[10,10])
                                self.dh_gripper.close()
                                self.movel([tcp[0],tcp[1],tcp[2]+40,tcp[3],tcp[4],tcp[5]],v=[10,10],a=[10,10])
                                time.sleep(5)
                                self.movel([tcp[0],tcp[1],tcp[2]-20,tcp[3],tcp[4],tcp[5]],v=[10,10],a=[10,10])
                                self.dh_gripper.open()
                                self.is_moving = False
                                self.state = "DONE"
                                a = self.go_search()
                        finally:
                            self.is_moving = False

                    threading.Thread(target=task, daemon=True).start()

            img = ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)))
            self.cam_label.config(image=img)
            self.cam_label.imgtk = img

        self.root.after(30, self.update_camera)

    def align_camera_x(self, X_cam,tcp):

        tolerance = 0.005   # 5 mm (meters)
        gain = 0.6          # tune slowly

        if abs(X_cam) < tolerance:
            print("✅ X aligned to 0")
            return True


        # Move opposite to X_cam
        correction_x = X_cam * 1000 * gain

        target = [
            tcp[0] + correction_x,
            tcp[1],
            tcp[2],
            tcp[3],
            tcp[4],
            tcp[5]
        ]

        print(f"Aligning X... X_cam={X_cam:.4f}")
        self.movel(target, v=[10,10], a=[10,10], ref=self.base, mod=self.abs_mode)

        return False

    def align_camera_y(self, Y_cam,tcp):

        tolerance = 0.005   # 5 mm
        gain = 0.6

        if abs(Y_cam) < tolerance:
            print("✅ Y aligned to 0")
            return True


        correction_y = -Y_cam * 1000 * gain

        target = [
            tcp[0],
            tcp[1] + correction_y,
            tcp[2],
            tcp[3],
            tcp[4],
            tcp[5]
        ]

        print(f"Aligning Y... Y_cam={Y_cam:.4f}")
        self.movel(target, v=[5,5], a=[5,5], ref=self.base, mod=self.abs_mode)

        return False

    def normalize_joints(self, raw):
        if isinstance(raw, tuple): raw = raw[0]
        if hasattr(raw, "j1"): return [raw.j1, raw.j2, raw.j3, raw.j4, raw.j5, raw.j6]
        return list(raw)

    def update_display(self):
        try:
            posx = self.get_current_posx()[0]
            for i, lbl in enumerate(self.cart_labels):
                lbl.config(text=f"{posx[i]:.2f}")
            joints = self.normalize_joints(self.get_current_posj())
            for i, lbl in enumerate(self.joint_labels):
                lbl.config(text=f"{joints[i]:.2f}")
        except Exception as e:
            print(f"⚠️ Display update error: {e}")
        self.root.after(500, self.update_display)

    def eeg_loop(self):
        board = init_eeg_board()

        while True:
            print("🧠 Collecting 30 seconds EEG...")
            self.state = "WAIT_EEG"

            time.sleep(30)

            data = board.get_current_board_data(WINDOW_SIZE)
            eeg_channels = BoardShim.get_eeg_channels(BoardIds.CYTON_BOARD.value)
            eeg = data[eeg_channels].T

            prediction = predict_eeg(eeg)

            if prediction == 0:
                print("🧠 LEFT → RED")
                self.target_color = "RED"
            else:
                print("🧠 RIGHT → GREEN")
                self.target_color = "GREEN"

            print("🔍 Going to SEARCH")
            self.state = "SEARCH"
            self.go_search()

            # Wait until search finishes
            while self.is_moving:
                time.sleep(1)

            print("📷 Starting TRACK mode")
            self.state = "TRACK"

            # Wait until pick completes
            while self.state == "TRACK":
                time.sleep(1)

            while self.is_moving:
                time.sleep(1)

            print("🔁 Cycle Complete — Restarting")
            self.target_color = None

def main():
    global camera_running
    rclpy.init()
    node = rclpy.create_node("banana_gui", namespace=ROBOT_ID)
    DR_init.__dsr__node = node
    from DSR_ROBOT2 import (movel, movej, posj, get_current_posx, get_current_posj,
                            set_velx, set_accx, set_robot_mode, DR_BASE, DR_MV_MOD_ABS, ROBOT_MODE_AUTONOMOUS)
    set_robot_mode(ROBOT_MODE_AUTONOMOUS)
    set_velx(5, 5)
    set_accx(10, 10)
    threading.Thread(target=camera_thread, daemon=True).start()
    root = tk.Tk()
    gui = CubeVisionGUI(root, locals())
    threading.Thread(target=gui.eeg_loop, daemon=True).start()
    try:
        root.mainloop()
    finally:
        camera_running = False
        pipeline.stop()
        rclpy.shutdown()

if __name__ == "__main__":
    main()