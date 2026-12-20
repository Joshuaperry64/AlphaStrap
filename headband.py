#!/usr/bin/env python3
"""
===============================================================================
HEADBAND VISUAL AI RIG — PC OPERATOR SUITE (headband_operator.py)
===============================================================================
Full desktop control station for your ESP32-S3-N16R8 Headband AI Camera.
Designed for PC desk testing & easy porting to Raspberry Pi 5 / AlphaLive.

Features:
  1. Live Camera Viewer : Connects to ESP32 MJPEG (:81/stream) or USB webcam,
     rotates 0/90/180/270 deg (for horizontal Game Boy shell mount), mirrors,
     measures motion delta, saves snapshots, and tunes ESP32 sensor/LED live.
  2. AI & AlphaLive Hub : Built-in REST clients for Gemini Vision, OpenAI /
     Ollama local VLMs, and Custom AlphaLive JSON Webhooks, with an Always-On
     motion-gated watchdog loop + offline TTS voice readout to your BT earpiece.
  3. Wi-Fi Provisioning : Scans PC Wi-Fi networks, pushes SSID/Password to the
     ESP32-S3 over USB-TTL (CH340) OR HTTP /wifi, with embedded Serial Monitor.
  4. Bluetooth & Audio  : Lists paired/nearby Bluetooth devices (Windows &
     Linux/Pi 5), opens OS Bluetooth & Sound routing panels, and tests audio.

Install Dependencies:
  pip install opencv-python pillow requests pyserial numpy pyttsx3

Run:
  python headband_operator.py
===============================================================================
"""

import os
import sys
import json
import time
import base64
import queue
import platform
import threading
import subprocess
from datetime import datetime
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox

import cv2
import numpy as np
import requests
from PIL import Image, ImageTk

# Optional imports with graceful degradation
try:
    import serial
    import serial.tools.list_ports
    HAS_SERIAL = True
except ImportError:
    HAS_SERIAL = False

try:
    import pyttsx3
    HAS_TTS = True
except ImportError:
    HAS_TTS = False

CONFIG_PATH = "operator_config.json"

DEFAULT_CONFIG = {
    "esp_host": "headband-ai.local",
    "stream_port": "81",
    "control_port": "80",
    "use_webcam_fallback": False,
    "rotation": "90 CW",
    "flip_h": False,
    "flip_v": False,
    "ai_provider": "Gemini Vision (REST)",
    "ai_api_key": "",
    "ai_model": "gemini-2.5-flash",
    "ai_endpoint": "http://localhost:11434/v1/chat/completions",
    "alphalive_url": "http://127.0.0.1:8000/vision/frame",
    "system_prompt": (
        "You are AlphaLive, a concise first-person wearable visual AI assistant "
        "mounted on the user's headband. Describe what is directly in front of "
        "the user, highlight useful details, hazards, or readable text in 1-3 "
        "short spoken sentences."
    ),
    "auto_interval_sec": 8,
    "motion_threshold": 4.0,
    "tts_enabled": True,
    "wifi_ssid": "",
    "wifi_pass": ""
}


class TTSWorker:
    """Thread-safe offline Text-to-Speech worker (routes straight to default BT earpiece)."""
    def __init__(self):
        self.q = queue.Queue()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def speak(self, text: str):
        if text and text.strip():
            self.q.put(text.strip())

    def _loop(self):
        engine = None
        if HAS_TTS:
            try:
                engine = pyttsx3.init()
                engine.setProperty("rate", 175)
            except Exception:
                engine = None
        while True:
            text = self.q.get()
            try:
                if engine:
                    engine.say(text)
                    engine.runAndWait()
                elif platform.system() == "Linux":
                    subprocess.run(["espeak", text], check=False)
                elif platform.system() == "Darwin":
                    subprocess.run(["say", text], check=False)
            except Exception:
                pass


class HeadbandOperatorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Headband Visual AI Rig — PC Operator Suite (AlphaLive Ready)")
        self.root.geometry("1220x800")
        self.root.minsize(980, 680)
        self.root.configure(bg="#0b0f19")

        self.cfg = self._load_config()
        self.tts = TTSWorker()

        # Video & Motion State
        self.streaming = False
        self.stream_thread = None
        self.latest_frame = None       # BGR numpy array (already rotated/flipped)
        self.prev_gray = None
        self.motion_score = 0.0
        self.fps_value = 0.0
        self.ai_busy = False
        self.always_on_enabled = False
        self.last_ai_time = 0.0
        self.last_btn_trigger_count = 0

        # Serial Monitor State
        self.ser = None
        self.serial_running = False
        self.serial_thread = None

        self._setup_styles()
        self._build_ui()
        self._refresh_serial_ports()

        # Background pollers
        self.root.after(150, self._ui_tick)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # -------------------------------------------------------------------------
    # Config Persistence
    # -------------------------------------------------------------------------
    def _load_config(self):
        data = dict(DEFAULT_CONFIG)
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    data.update(json.load(f))
            except Exception:
                pass
        return data

    def _save_config(self):
        try:
            self.cfg["esp_host"] = self.var_host.get().strip()
            self.cfg["stream_port"] = self.var_stream_port.get().strip()
            self.cfg["control_port"] = self.var_ctrl_port.get().strip()
            self.cfg["rotation"] = self.var_rotation.get()
            self.cfg["flip_h"] = self.var_flip_h.get()
            self.cfg["flip_v"] = self.var_flip_v.get()
            self.cfg["ai_provider"] = self.var_provider.get()
            self.cfg["ai_api_key"] = self.var_api_key.get().strip()
            self.cfg["ai_model"] = self.var_model.get().strip()
            self.cfg["ai_endpoint"] = self.var_endpoint.get().strip()
            self.cfg["alphalive_url"] = self.var_alphalive.get().strip()
            self.cfg["system_prompt"] = self.txt_sys_prompt.get("1.0", tk.END).strip()
            self.cfg["auto_interval_sec"] = int(self.var_interval.get())
            self.cfg["motion_threshold"] = float(self.var_motion_thresh.get())
            self.cfg["tts_enabled"] = self.var_tts.get()
            self.cfg["wifi_ssid"] = self.var_wifi_ssid.get().strip()
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, indent=2)
            self._set_status("Configuration saved to operator_config.json")
        except Exception as e:
            self._set_status(f"Save error: {e}")

    # -------------------------------------------------------------------------
    # Dark Theme Styling
    # -------------------------------------------------------------------------
    def _setup_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", background="#0b0f19", foreground="#e2e8f0", font=("Segoe UI", 10))
        style.configure("TFrame", background="#0b0f19")
        style.configure("Card.TFrame", background="#111827")
        style.configure("TLabel", background="#0b0f19", foreground="#e2e8f0")
        style.configure("Card.TLabel", background="#111827", foreground="#e2e8f0")
        style.configure("Title.TLabel", background="#0b0f19", foreground="#38bdf8", font=("Segoe UI", 13, "bold"))
        style.configure("TNotebook", background="#0b0f19", borderwidth=0)
        style.configure("TNotebook.Tab", background="#1e293b", foreground="#cbd5e1", padding=[14, 8], font=("Segoe UI", 10, "bold"))
        style.map("TNotebook.Tab", background=[("selected", "#0284c7")], foreground=[("selected", "#ffffff")])
        style.configure("Accent.TButton", background="#06b6d4", foreground="#020617", font=("Segoe UI", 10, "bold"), padding=6)
        style.map("Accent.TButton", background=[("active", "#22d3ee")])
        style.configure("Dark.TButton", background="#1e293b", foreground="#f8fafc", padding=6)
        style.map("Dark.TButton", background=[("active", "#334155")])

    # -------------------------------------------------------------------------
    # Main UI Construction
    # -------------------------------------------------------------------------
    def _build_ui(self):
        # Top Header Bar
        top = ttk.Frame(self.root, padding=(12, 10))
        top.pack(fill=tk.X)
        ttk.Label(top, text="HEADBAND VISUAL AI RIG  |  PC OPERATOR SUITE", style="Title.TLabel").pack(side=tk.LEFT)
        self.lbl_global_status = ttk.Label(top, text="Idle — Connect ESP32-S3 Stream or USB-TTL", foreground="#94a3b8")
        self.lbl_global_status.pack(side=tk.RIGHT)

        # Notebook Tabs
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        self.tab_vision = ttk.Frame(self.nb, padding=10)
        self.tab_ai     = ttk.Frame(self.nb, padding=10)
        self.tab_wifi   = ttk.Frame(self.nb, padding=10)
        self.tab_bt     = ttk.Frame(self.nb, padding=10)

        self.nb.add(self.tab_vision, text=" 1. Live Camera & Controls ")
        self.nb.add(self.tab_ai,     text=" 2. AI & AlphaLive Setup ")
        self.nb.add(self.tab_wifi,   text=" 3. Wi-Fi & USB Provisioning ")
        self.nb.add(self.tab_bt,     text=" 4. Bluetooth & Audio ")

        self._build_vision_tab()
        self._build_ai_tab()
        self._build_wifi_tab()
        self._build_bt_tab()

    # -------------------------------------------------------------------------
    # TAB 1: LIVE CAMERA VIEWER & ESP32 CONTROLS
    # -------------------------------------------------------------------------
    def _build_vision_tab(self):
        # Connection Toolbar
        bar = ttk.Frame(self.tab_vision, style="Card.TFrame", padding=10)
        bar.pack(fill=tk.X, pady=(0, 8))

        self.var_host = tk.StringVar(value=self.cfg["esp_host"])
        self.var_stream_port = tk.StringVar(value=self.cfg["stream_port"])
        self.var_ctrl_port = tk.StringVar(value=self.cfg["control_port"])
        self.var_rotation = tk.StringVar(value=self.cfg["rotation"])
        self.var_flip_h = tk.BooleanVar(value=self.cfg["flip_h"])
        self.var_flip_v = tk.BooleanVar(value=self.cfg["flip_v"])

        ttk.Label(bar, text="ESP32 IP / Host:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 5))
        tk.Entry(bar, textvariable=self.var_host, width=18, bg="#0b0f19", fg="#38bdf8", insertbackground="white", relief=tk.FLAT).pack(side=tk.LEFT, padx=4, ipady=4)

        ttk.Label(bar, text="Stream:", style="Card.TLabel").pack(side=tk.LEFT, padx=(6, 3))
        tk.Entry(bar, textvariable=self.var_stream_port, width=5, bg="#0b0f19", fg="white", insertbackground="white", relief=tk.FLAT).pack(side=tk.LEFT, padx=2, ipady=4)

        ttk.Label(bar, text="Ctrl:", style="Card.TLabel").pack(side=tk.LEFT, padx=(6, 3))
        tk.Entry(bar, textvariable=self.var_ctrl_port, width=5, bg="#0b0f19", fg="white", insertbackground="white", relief=tk.FLAT).pack(side=tk.LEFT, padx=2, ipady=4)

        self.btn_connect = ttk.Button(bar, text="Connect Stream", style="Accent.TButton", command=self.toggle_stream)
        self.btn_connect.pack(side=tk.LEFT, padx=8)

        ttk.Button(bar, text="Test PC Webcam", style="Dark.TButton", command=self.start_webcam_test).pack(side=tk.LEFT, padx=4)
        ttk.Button(bar, text="Save Snapshot", style="Dark.TButton", command=self.save_snapshot).pack(side=tk.LEFT, padx=4)
        ttk.Button(bar, text="Ping ESP Status", style="Dark.TButton", command=self.fetch_esp_status).pack(side=tk.LEFT, padx=4)

        # Split Layout: Video Canvas Left + Controls/AI Feed Right
        body = ttk.Frame(self.tab_vision)
        body.pack(fill=tk.BOTH, expand=True)

        # Left Video Pane
        left = ttk.Frame(body, style="Card.TFrame", padding=8)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))

        self.video_label = tk.Label(
            left,
            text="No Video Stream Active\n\nEnter ESP32 IP (or headband-ai.local) and click Connect Stream",
            bg="#050810",
            fg="#64748b",
            font=("Consolas", 11)
        )
        self.video_label.pack(fill=tk.BOTH, expand=True)

        # Telemetry Footer under video
        tele = ttk.Frame(left, style="Card.TFrame", padding=(4, 6))
        tele.pack(fill=tk.X)
        self.lbl_fps = ttk.Label(tele, text="FPS: 0.0", style="Card.TLabel", foreground="#34d399")
        self.lbl_fps.pack(side=tk.LEFT, padx=(0, 14))
        self.lbl_motion = ttk.Label(tele, text="Motion Delta: 0.0%", style="Card.TLabel", foreground="#fbbf24")
        self.lbl_motion.pack(side=tk.LEFT, padx=(0, 14))
        self.lbl_sensor = ttk.Label(tele, text="Sensor: --", style="Card.TLabel", foreground="#c084fc")
        self.lbl_sensor.pack(side=tk.LEFT)

        # Quick Ask AI Bar under Video
        ask_bar = ttk.Frame(left, style="Card.TFrame", padding=(0, 6))
        ask_bar.pack(fill=tk.X)
        self.var_quick_prompt = tk.StringVar(value="What am I looking at right now?")
        tk.Entry(ask_bar, textvariable=self.var_quick_prompt, bg="#0b0f19", fg="white", insertbackground="white", relief=tk.FLAT).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6), ipady=6)
        ttk.Button(ask_bar, text="Inspect Frame with AI", style="Accent.TButton", command=self.trigger_ai_inspection).pack(side=tk.LEFT)

        # Right Control Sidebar
        right = ttk.Frame(body, style="Card.TFrame", padding=10, width=340)
        right.pack(side=tk.RIGHT, fill=tk.Y)
        right.pack_propagate(False)

        ttk.Label(right, text="Orientation (Horizontal Shell)", style="Card.TLabel", font=("Segoe UI", 10, "bold"), foreground="#c084fc").pack(anchor="w", pady=(0, 4))
        rot_row = ttk.Frame(right, style="Card.TFrame")
        rot_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Combobox(rot_row, textvariable=self.var_rotation, values=["0", "90 CW", "180", "90 CCW"], state="readonly", width=12).pack(side=tk.LEFT, padx=(0, 8))
        tk.Checkbutton(rot_row, text="Flip H", variable=self.var_flip_h, bg="#111827", fg="#e2e8f0", selectcolor="#0b0f19").pack(side=tk.LEFT)
        tk.Checkbutton(rot_row, text="Flip V", variable=self.var_flip_v, bg="#111827", fg="#e2e8f0", selectcolor="#0b0f19").pack(side=tk.LEFT)

        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=8)
        ttk.Label(right, text="ESP32 Hardware Sensor & LED", style="Card.TLabel", font=("Segoe UI", 10, "bold"), foreground="#38bdf8").pack(anchor="w", pady=(0, 6))

        res_row = ttk.Frame(right, style="Card.TFrame")
        res_row.pack(fill=tk.X, pady=2)
        ttk.Label(res_row, text="Res:", style="Card.TLabel", width=6).pack(side=tk.LEFT)
        self.var_esp_res = tk.StringVar(value="SVGA (800x600)")
        res_cb = ttk.Combobox(res_row, textvariable=self.var_esp_res, state="readonly", values=[
            "VGA (640x480)", "SVGA (800x600)", "XGA (1024x768)", "HD (1280x720)"
        ], width=16)
        res_cb.pack(side=tk.LEFT, padx=4)
        ttk.Button(res_row, text="Set", style="Dark.TButton", command=self.apply_esp_resolution).pack(side=tk.LEFT)

        led_row = ttk.Frame(right, style="Card.TFrame")
        led_row.pack(fill=tk.X, pady=6)
        ttk.Label(led_row, text="LED:", style="Card.TLabel", width=6).pack(side=tk.LEFT)
        for name, code in [("Off", 0), ("Grn", 1), ("Blu", 2), ("Purp", 3), ("Red", 4)]:
            ttk.Button(led_row, text=name, style="Dark.TButton", width=4,
                       command=lambda c=code: self.send_esp_control("led", c)).pack(side=tk.LEFT, padx=1)

        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=8)

        # Always-Active Watchdog Toggle
        self.btn_always_on = ttk.Button(right, text="Start Always-Active AI Loop", style="Accent.TButton", command=self.toggle_always_on)
        self.btn_always_on.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(right, text="Live AI / AlphaLive Log", style="Card.TLabel", font=("Segoe UI", 10, "bold"), foreground="#34d399").pack(anchor="w")
        self.txt_ai_log = scrolledtext.ScrolledText(right, bg="#070a12", fg="#e2e8f0", font=("Consolas", 9), wrap=tk.WORD, relief=tk.FLAT)
        self.txt_ai_log.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

    # -------------------------------------------------------------------------
    # TAB 2: AI INTEGRATION & ALPHALIVE BRIDGE CONFIGURATION
    # -------------------------------------------------------------------------
    def _build_ai_tab(self):
        card = ttk.Frame(self.tab_ai, style="Card.TFrame", padding=16)
        card.pack(fill=tk.BOTH, expand=True)

        self.var_provider = tk.StringVar(value=self.cfg["ai_provider"])
        self.var_api_key = tk.StringVar(value=self.cfg["ai_api_key"])
        self.var_model = tk.StringVar(value=self.cfg["ai_model"])
        self.var_endpoint = tk.StringVar(value=self.cfg["ai_endpoint"])
        self.var_alphalive = tk.StringVar(value=self.cfg["alphalive_url"])
        self.var_interval = tk.IntVar(value=self.cfg["auto_interval_sec"])
        self.var_motion_thresh = tk.DoubleVar(value=self.cfg["motion_threshold"])
        self.var_tts = tk.BooleanVar(value=self.cfg["tts_enabled"])

        ttk.Label(card, text="AI Vision Backend & AlphaLive Port Configuration", style="Card.TLabel", font=("Segoe UI", 12, "bold"), foreground="#38bdf8").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))

        fields = [
            ("Active AI Provider:", ttk.Combobox(card, textvariable=self.var_provider, state="readonly", width=45, values=[
                "Gemini Vision (REST)",
                "OpenAI-Compatible / Local Ollama",
                "AlphaLive Custom Webhook"
            ])),
            ("API Key (Gemini / OpenAI):", tk.Entry(card, textvariable=self.var_api_key, show="*", width=55, bg="#0b0f19", fg="white", insertbackground="white", relief=tk.FLAT)),
            ("Model Name:", tk.Entry(card, textvariable=self.var_model, width=55, bg="#0b0f19", fg="#34d399", insertbackground="white", relief=tk.FLAT)),
            ("OpenAI / Ollama Endpoint URL:", tk.Entry(card, textvariable=self.var_endpoint, width=55, bg="#0b0f19", fg="white", insertbackground="white", relief=tk.FLAT)),
            ("AlphaLive / Modal Webhook URL:", tk.Entry(card, textvariable=self.var_alphalive, width=55, bg="#0b0f19", fg="#c084fc", insertbackground="white", relief=tk.FLAT)),
        ]

        for idx, (label, widget) in enumerate(fields, start=1):
            ttk.Label(card, text=label, style="Card.TLabel").grid(row=idx, column=0, sticky="w", pady=6, padx=(0, 12))
            widget.grid(row=idx, column=1, sticky="ew", pady=6, ipady=4)

        # Always-Active Loop Controls
        loop_row = ttk.Frame(card, style="Card.TFrame")
        loop_row.grid(row=6, column=0, columnspan=2, sticky="ew", pady=10)
        ttk.Label(loop_row, text="Auto-Watch Interval (sec):", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 6))
        tk.Spinbox(loop_row, from_=2, to=120, textvariable=self.var_interval, width=6, bg="#0b0f19", fg="white").pack(side=tk.LEFT, padx=(0, 16))
        ttk.Label(loop_row, text="Motion Gate Threshold (%):", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 6))
        tk.Spinbox(loop_row, from_=0.0, to=40.0, increment=0.5, textvariable=self.var_motion_thresh, width=6, bg="#0b0f19", fg="white").pack(side=tk.LEFT, padx=(0, 16))
        tk.Checkbutton(loop_row, text="Speak Responses via TTS (Bluetooth Earpiece)", variable=self.var_tts, bg="#111827", fg="#34d399", selectcolor="#0b0f19").pack(side=tk.LEFT)

        ttk.Label(card, text="System Persona / Always-Active Vision Prompt:", style="Card.TLabel").grid(row=7, column=0, columnspan=2, sticky="w", pady=(8, 4))
        self.txt_sys_prompt = scrolledtext.ScrolledText(card, height=6, bg="#0b0f19", fg="#e2e8f0", font=("Consolas", 10), wrap=tk.WORD, relief=tk.FLAT)
        self.txt_sys_prompt.grid(row=8, column=0, columnspan=2, sticky="nsew", pady=(0, 10))
        self.txt_sys_prompt.insert("1.0", self.cfg["system_prompt"])

        btn_row = ttk.Frame(card, style="Card.TFrame")
        btn_row.grid(row=9, column=0, columnspan=2, sticky="w")
        ttk.Button(btn_row, text="Save AI Configuration", style="Accent.TButton", command=self._save_config).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_row, text="Test TTS Voice Output", style="Dark.TButton",
                   command=lambda: self.tts.speak("AlphaLive headband vision system online and ready.")).pack(side=tk.LEFT)

        card.columnconfigure(1, weight=1)
        card.rowconfigure(8, weight=1)

    # -------------------------------------------------------------------------
    # TAB 3: WI-FI PROVISIONING & USB-TTL SERIAL MONITOR
    # -------------------------------------------------------------------------
    def _build_wifi_tab(self):
        top = ttk.Frame(self.tab_wifi, style="Card.TFrame", padding=14)
        top.pack(fill=tk.X, pady=(0, 10))

        self.var_com_port = tk.StringVar()
        self.var_wifi_ssid = tk.StringVar(value=self.cfg["wifi_ssid"])
        self.var_wifi_pass = tk.StringVar(value=self.cfg["wifi_pass"])

        ttk.Label(top, text="ESP32-S3 Wi-Fi Provisioning (USB-TTL or LAN HTTP)", style="Card.TLabel", font=("Segoe UI", 12, "bold"), foreground="#fbbf24").grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))

        # Serial Port Row
        ttk.Label(top, text="USB-TTL Serial Port:", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=5)
        self.cb_ports = ttk.Combobox(top, textvariable=self.var_com_port, state="readonly", width=36)
        self.cb_ports.grid(row=1, column=1, sticky="ew", padx=6, pady=5)
        ttk.Button(top, text="Refresh Ports", style="Dark.TButton", command=self._refresh_serial_ports).grid(row=1, column=2, padx=4)
        self.btn_serial = ttk.Button(top, text="Open Serial Monitor", style="Accent.TButton", command=self.toggle_serial)
        self.btn_serial.grid(row=1, column=3, padx=4)

        # Wi-Fi SSID Row
        ttk.Label(top, text="Wi-Fi Network (SSID):", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=5)
        self.cb_ssid = ttk.Combobox(top, textvariable=self.var_wifi_ssid, width=36)
        self.cb_ssid.grid(row=2, column=1, sticky="ew", padx=6, pady=5)
        ttk.Button(top, text="Scan PC Wi-Fi", style="Dark.TButton", command=self.scan_pc_wifi).grid(row=2, column=2, padx=4)
        ttk.Button(top, text="Push Wi-Fi via USB-TTL", style="Accent.TButton", command=self.push_wifi_serial).grid(row=2, column=3, padx=4)

        # Wi-Fi Password Row
        ttk.Label(top, text="Wi-Fi Password:", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=5)
        tk.Entry(top, textvariable=self.var_wifi_pass, show="*", width=38, bg="#0b0f19", fg="white", insertbackground="white", relief=tk.FLAT).grid(row=3, column=1, sticky="ew", padx=6, pady=5, ipady=4)
        ttk.Button(top, text="Query ESP Status (USB)", style="Dark.TButton", command=lambda: self.send_serial_cmd("STATUS")).grid(row=3, column=2, padx=4)
        ttk.Button(top, text="Push Wi-Fi via HTTP", style="Dark.TButton", command=self.push_wifi_http).grid(row=3, column=3, padx=4)

        top.columnconfigure(1, weight=1)

        # Embedded Serial Monitor Output
        mon_frame = ttk.Frame(self.tab_wifi, style="Card.TFrame", padding=12)
        mon_frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(mon_frame, text="Live ESP32-S3 Serial Console (115200 baud — Auto-captures IP Address)", style="Card.TLabel", foreground="#38bdf8").pack(anchor="w", pady=(0, 6))
        self.txt_serial = scrolledtext.ScrolledText(mon_frame, bg="#050810", fg="#34d399", font=("Consolas", 10), relief=tk.FLAT)
        self.txt_serial.pack(fill=tk.BOTH, expand=True)

        cmd_row = ttk.Frame(mon_frame, style="Card.TFrame", padding=(0, 6))
        cmd_row.pack(fill=tk.X)
        self.var_serial_cmd = tk.StringVar()
        tk.Entry(cmd_row, textvariable=self.var_serial_cmd, bg="#0b0f19", fg="white", insertbackground="white", relief=tk.FLAT).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6), ipady=5)
        ttk.Button(cmd_row, text="Send Command", style="Dark.TButton", command=self._send_manual_serial).pack(side=tk.LEFT)

    # -------------------------------------------------------------------------
    # TAB 4: BLUETOOTH & AUDIO ROUTING DECK
    # -------------------------------------------------------------------------
    def _build_bt_tab(self):
        card = ttk.Frame(self.tab_bt, style="Card.TFrame", padding=16)
        card.pack(fill=tk.BOTH, expand=True)

        ttk.Label(card, text="Bluetooth Audio & Sony Headband Node Manager", style="Card.TLabel", font=("Segoe UI", 12, "bold"), foreground="#38bdf8").pack(anchor="w", pady=(0, 6))
        ttk.Label(card, text="Use this panel to verify your independent Sony Bluetooth audio board / headset connection and test voice routing.", style="Card.TLabel", foreground="#94a3b8").pack(anchor="w", pady=(0, 12))

        btns = ttk.Frame(card, style="Card.TFrame")
        btns.pack(fill=tk.X, pady=(0, 10))
        ttk.Button(btns, text="Scan System Bluetooth Devices", style="Accent.TButton", command=self.scan_bluetooth).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="Open OS Bluetooth Settings", style="Dark.TButton", command=self.open_os_bluetooth).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="Open OS Audio / Mic Settings", style="Dark.TButton", command=self.open_os_sound).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="Test Earpiece Audio (TTS)", style="Dark.TButton",
                   command=lambda: self.tts.speak("Testing Bluetooth earpiece audio. Headband link confirmed.")).pack(side=tk.LEFT)

        self.txt_bt_log = scrolledtext.ScrolledText(card, bg="#050810", fg="#e2e8f0", font=("Consolas", 10), relief=tk.FLAT)
        self.txt_bt_log.pack(fill=tk.BOTH, expand=True)
        self.txt_bt_log.insert(tk.END, "Click 'Scan System Bluetooth Devices' to inspect paired & active BT adapters/headsets.\n")

    # -------------------------------------------------------------------------
    # VIDEO STREAMING & IMAGE ROTATION LOGIC
    # -------------------------------------------------------------------------
    def toggle_stream(self):
        if self.streaming:
            self.streaming = False
            self.btn_connect.configure(text="Connect Stream")
            self._set_status("Stream disconnected.")
            return

        self._save_config()
        host = self.var_host.get().strip()
        port = self.var_stream_port.get().strip() or "81"
        url = f"http://{host}:{port}/stream"
        self.streaming = True
        self.btn_connect.configure(text="Disconnect")
        self._set_status(f"Connecting to {url} ...")
        self.stream_thread = threading.Thread(target=self._mjpeg_worker, args=(url,), daemon=True)
        self.stream_thread.start()

    def start_webcam_test(self):
        if self.streaming:
            self.streaming = False
            time.sleep(0.2)
        self.streaming = True
        self.btn_connect.configure(text="Disconnect")
        self._set_status("Opening local PC webcam (index 0)...")
        self.stream_thread = threading.Thread(target=self._webcam_worker, daemon=True)
        self.stream_thread.start()

    def _apply_orientation(self, frame):
        rot = self.var_rotation.get()
        if rot == "90 CW":
            frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
        elif rot == "180":
            frame = cv2.rotate(frame, cv2.ROTATE_180)
        elif rot == "90 CCW":
            frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)

        if self.var_flip_h.get():
            frame = cv2.flip(frame, 1)
        if self.var_flip_v.get():
            frame = cv2.flip(frame, 0)
        return frame

    def _update_motion_score(self, frame):
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray, (160, 120))
        gray = cv2.GaussianBlur(gray, (9, 9), 0)
        if self.prev_gray is not None and self.prev_gray.shape == gray.shape:
            diff = cv2.absdiff(self.prev_gray, gray)
            _, thresh = cv2.threshold(diff, 22, 255, cv2.THRESH_BINARY)
            self.motion_score = (np.count_nonzero(thresh) / thresh.size) * 100.0
        self.prev_gray = gray

    def _mjpeg_worker(self, url):
        """Reliable raw HTTP MJPEG reader (handles ESP32 boundary framing cleanly)."""
        frame_count = 0
        t0 = time.time()
        while self.streaming:
            try:
                with requests.get(url, stream=True, timeout=6) as r:
                    r.raise_for_status()
                    self.root.after(0, lambda: self._set_status(f"Live stream connected: {url}"))
                    buf = b""
                    for chunk in r.iter_content(chunk_size=4096):
                        if not self.streaming:
                            break
                        buf += chunk
                        start = buf.find(b"\xff\xd8")
                        end = buf.find(b"\xff\xd9")
                        if start != -1 and end != -1 and end > start:
                            jpg = buf[start:end + 2]
                            buf = buf[end + 2:]
                            arr = np.frombuffer(jpg, dtype=np.uint8)
                            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                            if frame is not None:
                                frame = self._apply_orientation(frame)
                                self._update_motion_score(frame)
                                self.latest_frame = frame
                                frame_count += 1
                                dt = time.time() - t0
                                if dt >= 1.0:
                                    self.fps_value = frame_count / dt
                                    frame_count = 0
                                    t0 = time.time()
            except Exception as e:
                if self.streaming:
                    self.root.after(0, lambda err=str(e): self._set_status(f"Stream retry ({err[:50]})..."))
                    time.sleep(1.5)

    def _webcam_worker(self):
        cap = cv2.VideoCapture(0)
        if not cap.isOpened():
            self.streaming = False
            self.root.after(0, lambda: self._set_status("Could not open local webcam 0."))
            return
        frame_count = 0
        t0 = time.time()
        while self.streaming:
            ok, frame = cap.read()
            if ok and frame is not None:
                frame = self._apply_orientation(frame)
                self._update_motion_score(frame)
                self.latest_frame = frame
                frame_count += 1
                dt = time.time() - t0
                if dt >= 1.0:
                    self.fps_value = frame_count / dt
                    frame_count = 0
                    t0 = time.time()
            time.sleep(0.02)
        cap.release()

    def _ui_tick(self):
        """Refreshes Tkinter video display & drives the Always-Active AI Watchdog."""
        if self.latest_frame is not None:
            rgb = cv2.cvtColor(self.latest_frame, cv2.COLOR_BGR2RGB)
            h, w = rgb.shape[:2]
            max_w = max(self.video_label.winfo_width() - 8, 320)
            max_h = max(self.video_label.winfo_height() - 8, 240)
            scale = min(max_w / w, max_h / h)
            new_w, new_h = max(1, int(w * scale)), max(1, int(h * scale))
            img = Image.fromarray(cv2.resize(rgb, (new_w, new_h)))
            imgtk = ImageTk.PhotoImage(image=img)
            self.video_label.imgtk = imgtk
            self.video_label.configure(image=imgtk, text="")

            self.lbl_fps.configure(text=f"FPS: {self.fps_value:.1f}")
            self.lbl_motion.configure(text=f"Motion Delta: {self.motion_score:.1f}%")

            # Always-Active AI Watchdog Check
            if self.always_on_enabled and not self.ai_busy:
                now = time.time()
                interval = max(2, int(self.var_interval.get()))
                thresh = float(self.var_motion_thresh.get())
                if (now - self.last_ai_time) >= interval and self.motion_score >= thresh:
                    self.last_ai_time = now
                    self.trigger_ai_inspection(auto=True)

        self.root.after(45, self._ui_tick)

    def save_snapshot(self):
        if self.latest_frame is None:
            messagebox.showinfo("Snapshot", "No active video frame to save yet.")
            return
        fname = f"headband_snap_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
        cv2.imwrite(fname, self.latest_frame)
        self._set_status(f"Saved snapshot: {fname}")

    # -------------------------------------------------------------------------
    # ESP32 HTTP CONTROL API
    # -------------------------------------------------------------------------
    def _esp_base_url(self):
        host = self.var_host.get().strip()
        port = self.var_ctrl_port.get().strip() or "80"
        return f"http://{host}:{port}"

    def send_esp_control(self, var_name, val):
        def _worker():
            try:
                url = f"{self._esp_base_url()}/control?var={var_name}&val={val}"
                r = requests.get(url, timeout=3)
                self.root.after(0, lambda: self._set_status(f"ESP32 {var_name}={val} -> {r.text}"))
            except Exception as e:
                self.root.after(0, lambda: self._set_status(f"ESP control error: {e}"))
        threading.Thread(target=_worker, daemon=True).start()

    def apply_esp_resolution(self):
        # Espressif framesize_t enum integers: VGA=8, SVGA=9, XGA=10, HD=11
        mapping = {"VGA (640x480)": 8, "SVGA (800x600)": 9, "XGA (1024x768)": 10, "HD (1280x720)": 11}
        val = mapping.get(self.var_esp_res.get(), 9)
        self.send_esp_control("framesize", val)

    def fetch_esp_status(self):
        def _worker():
            try:
                r = requests.get(f"{self._esp_base_url()}/status", timeout=3)
                data = r.json()
                sensor = data.get("sensor", "?")
                rssi = data.get("rssi", 0)
                psram = data.get("psram_free", 0) // 1024
                self.root.after(0, lambda: self.lbl_sensor.configure(text=f"Sensor: {sensor} | {rssi}dBm | PSRAM {psram}KB"))
                self.root.after(0, lambda: self._set_status(f"ESP32 Online ({data.get('ip')})"))
            except Exception as e:
                self.root.after(0, lambda: self._set_status(f"Ping failed: {e}"))
        threading.Thread(target=_worker, daemon=True).start()

    # -------------------------------------------------------------------------
    # AI VISION & ALPHALIVE INTEGRATION ENGINE
    # -------------------------------------------------------------------------
    def toggle_always_on(self):
        self.always_on_enabled = not self.always_on_enabled
        if self.always_on_enabled:
            self.last_ai_time = 0.0
            self.btn_always_on.configure(text="STOP Always-Active AI Loop")
            self._log_ai("SYSTEM", "Always-Active Watchdog ENABLED.")
        else:
            self.btn_always_on.configure(text="Start Always-Active AI Loop")
            self._log_ai("SYSTEM", "Always-Active Watchdog PAUSED.")

    def trigger_ai_inspection(self, auto=False):
        if self.latest_frame is None:
            if not auto:
                self._log_ai("WARN", "Connect a camera stream first before calling AI.")
            return
        if self.ai_busy:
            return
        self.ai_busy = True
        frame_copy = self.latest_frame.copy()
        prompt = self.var_quick_prompt.get().strip() if not auto else "Analyze the current scene for anything notable or changed."
        threading.Thread(target=self._run_ai_request, args=(frame_copy, prompt), daemon=True).start()

    def _run_ai_request(self, frame, user_prompt):
        try:
            self.root.after(0, lambda: self._set_status("Querying Vision AI..."))
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            if not ok:
                raise RuntimeError("Failed to encode JPEG frame")
            b64_img = base64.b64encode(buf.tobytes()).decode("utf-8")

            provider = self.var_provider.get()
            sys_prompt = self.txt_sys_prompt.get("1.0", tk.END).strip()
            api_key = self.var_api_key.get().strip()
            model = self.var_model.get().strip()

            reply = ""

            if provider == "Gemini Vision (REST)":
                if not api_key:
                    raise ValueError("Enter your Gemini API Key in Tab 2 first.")
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                payload = {
                    "system_instruction": {"parts": [{"text": sys_prompt}]},
                    "contents": [{
                        "parts": [
                            {"text": user_prompt},
                            {"inline_data": {"mime_type": "image/jpeg", "data": b64_img}}
                        ]
                    }]
                }
                r = requests.post(url, json=payload, timeout=25)
                r.raise_for_status()
                j = r.json()
                reply = j["candidates"][0]["content"]["parts"][0]["text"]

            elif provider == "OpenAI-Compatible / Local Ollama":
                endpoint = self.var_endpoint.get().strip()
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                payload = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_prompt},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
                            ]
                        }
                    ]
                }
                r = requests.post(endpoint, headers=headers, json=payload, timeout=35)
                r.raise_for_status()
                reply = r.json()["choices"][0]["message"]["content"]

            else:
                # AlphaLive / Modal Custom Webhook
                hook = self.var_alphalive.get().strip()
                payload = {
                    "source": "headband-esp32s3",
                    "timestamp": datetime.utcnow().isoformat() + "Z",
                    "motion_score": round(self.motion_score, 2),
                    "system_prompt": sys_prompt,
                    "prompt": user_prompt,
                    "image_b64": b64_img
                }
                r = requests.post(hook, json=payload, timeout=25)
                r.raise_for_status()
                try:
                    j = r.json()
                    reply = j.get("response") or j.get("text") or j.get("reply") or json.dumps(j)
                except Exception:
                    reply = r.text

            self.root.after(0, lambda txt=reply: self._log_ai("AI", txt))
            if self.var_tts.get():
                self.tts.speak(reply)
            self.root.after(0, lambda: self._set_status("AI response received."))

        except Exception as e:
            self.root.after(0, lambda err=str(e): self._log_ai("ERROR", err))
            self.root.after(0, lambda: self._set_status("AI request failed."))
        finally:
            self.ai_busy = False

    def _log_ai(self, tag, text):
        ts = datetime.now().strftime("%H:%M:%S")
        self.txt_ai_log.insert(tk.END, f"[{ts}] {tag}: {text}\n\n")
        self.txt_ai_log.see(tk.END)

    # -------------------------------------------------------------------------
    # WI-FI PROVISIONING & USB-TTL SERIAL MONITOR
    # -------------------------------------------------------------------------
    def _refresh_serial_ports(self):
        if not HAS_SERIAL:
            self.cb_ports["values"] = ["pyserial not installed"]
            return
        ports = [f"{p.device} — {p.description}" for p in serial.tools.list_ports.comports()]
        self.cb_ports["values"] = ports or ["No COM/TTY ports found"]
        if ports:
            self.cb_ports.current(0)

    def _selected_com_device(self):
        val = self.var_com_port.get()
        return val.split(" — ")[0].strip() if " — " in val else val.strip()

    def toggle_serial(self):
        if not HAS_SERIAL:
            messagebox.showerror("Missing Package", "Run: pip install pyserial")
            return
        if self.serial_running:
            self.serial_running = False
            try:
                if self.ser:
                    self.ser.close()
            except Exception:
                pass
            self.btn_serial.configure(text="Open Serial Monitor")
            return

        dev = self._selected_com_device()
        if not dev or "No COM" in dev:
            messagebox.showwarning("Serial Port", "Select a valid USB-TTL COM port first.")
            return
        try:
            self.ser = serial.Serial(dev, 115200, timeout=0.2)
            self.serial_running = True
            self.btn_serial.configure(text="Close Serial Monitor")
            self.serial_thread = threading.Thread(target=self._serial_reader, daemon=True)
            self.serial_thread.start()
            self._append_serial(f"--- Connected to {dev} @ 115200 baud ---\n")
        except Exception as e:
            messagebox.showerror("Serial Error", str(e))

    def _serial_reader(self):
        while self.serial_running and self.ser:
            try:
                line = self.ser.readline().decode("utf-8", errors="replace")
                if line:
                    self.root.after(0, lambda s=line: self._append_serial(s))
                    clean = line.strip()
                    if clean.startswith("IP:"):
                        ip = clean.split("IP:", 1)[1].strip()
                        self.root.after(0, lambda detected=ip: self._on_ip_detected(detected))
                    elif clean.startswith("BTN_TRIGGER:"):
                        self.root.after(0, self.trigger_ai_inspection)
            except Exception:
                break

    def _on_ip_detected(self, ip):
        self.var_host.set(ip)
        self._set_status(f"Auto-detected ESP32 IP via USB-TTL: {ip}")

    def _append_serial(self, text):
        self.txt_serial.insert(tk.END, text)
        self.txt_serial.see(tk.END)

    def send_serial_cmd(self, cmd):
        if not self.ser or not self.serial_running:
            messagebox.showwarning("Serial Closed", "Open the Serial Monitor on your TTL port first.")
            return
        try:
            self.ser.write((cmd + "\n").encode("utf-8"))
            self._append_serial(f">>> {cmd}\n")
        except Exception as e:
            self._append_serial(f"ERR: {e}\n")

    def _send_manual_serial(self):
        cmd = self.var_serial_cmd.get().strip()
        if cmd:
            self.send_serial_cmd(cmd)
            self.var_serial_cmd.set("")

    def push_wifi_serial(self):
        ssid = self.var_wifi_ssid.get().strip()
        pw = self.var_wifi_pass.get().strip()
        if not ssid:
            messagebox.showwarning("Wi-Fi", "Enter a Wi-Fi SSID first.")
            return
        self.send_serial_cmd(f"WIFI:{ssid}|{pw}")
        self._save_config()

    def push_wifi_http(self):
        ssid = self.var_wifi_ssid.get().strip()
        pw = self.var_wifi_pass.get().strip()
        if not ssid:
            messagebox.showwarning("Wi-Fi", "Enter a Wi-Fi SSID first.")
            return
        def _worker():
            try:
                r = requests.get(f"{self._esp_base_url()}/wifi", params={"ssid": ssid, "pass": pw}, timeout=5)
                self.root.after(0, lambda: self._set_status(f"HTTP Wi-Fi Push: {r.text}"))
            except Exception as e:
                self.root.after(0, lambda: self._set_status(f"HTTP Wi-Fi error: {e}"))
        threading.Thread(target=_worker, daemon=True).start()

    def scan_pc_wifi(self):
        def _worker():
            ssids = []
            try:
                os_name = platform.system()
                if os_name == "Windows":
                    out = subprocess.check_output(["netsh", "wlan", "show", "networks"], text=True, errors="ignore")
                    for line in out.splitlines():
                        if "SSID" in line and "BSSID" not in line and ":" in line:
                            name = line.split(":", 1)[1].strip()
                            if name and name not in ssids:
                                ssids.append(name)
                elif os_name == "Linux":
                    out = subprocess.check_output(["nmcli", "-t", "-f", "SSID", "dev", "wifi"], text=True, errors="ignore")
                    ssids = sorted({line.strip() for line in out.splitlines() if line.strip()})
            except Exception as e:
                self.root.after(0, lambda: self._set_status(f"Wi-Fi scan error: {e}"))
            self.root.after(0, lambda: self._populate_ssids(ssids))
        threading.Thread(target=_worker, daemon=True).start()

    def _populate_ssids(self, ssids):
        if ssids:
            self.cb_ssid["values"] = ssids
            if not self.var_wifi_ssid.get():
                self.var_wifi_ssid.set(ssids[0])
            self._set_status(f"Found {len(ssids)} Wi-Fi networks.")
        else:
            self._set_status("No Wi-Fi networks returned (or Wi-Fi adapter disabled).")

    # -------------------------------------------------------------------------
    # BLUETOOTH & AUDIO SYSTEM INTEGRATION
    # -------------------------------------------------------------------------
    def scan_bluetooth(self):
        self.txt_bt_log.delete("1.0", tk.END)
        self.txt_bt_log.insert(tk.END, "Scanning system Bluetooth devices...\n")

        def _worker():
            os_name = platform.system()
            output = ""
            try:
                if os_name == "Windows":
                    cmd = ["powershell", "-NoProfile", "-Command",
                           "Get-PnpDevice -Class Bluetooth | Select-Object Status, FriendlyName | Format-Table -AutoSize"]
                    output = subprocess.check_output(cmd, text=True, errors="ignore")
                elif os_name == "Linux":
                    output = subprocess.check_output(["bluetoothctl", "devices"], text=True, errors="ignore")
                else:
                    output = "Bluetooth CLI scan is tailored for Windows & Linux/Pi 5."
            except Exception as e:
                output = f"Bluetooth scan error: {e}"
            self.root.after(0, lambda: self.txt_bt_log.insert(tk.END, output + "\n"))

        threading.Thread(target=_worker, daemon=True).start()

    def open_os_bluetooth(self):
        os_name = platform.system()
        if os_name == "Windows":
            os.system("start ms-settings:bluetooth")
        elif os_name == "Linux":
            subprocess.Popen(["blueman-manager"], start_new_session=True)

    def open_os_sound(self):
        os_name = platform.system()
        if os_name == "Windows":
            os.system("start ms-settings:sound")
        elif os_name == "Linux":
            subprocess.Popen(["pavucontrol"], start_new_session=True)

    def _set_status(self, msg):
        self.lbl_global_status.configure(text=msg)

    def _on_close(self):
        self.streaming = False
        self.serial_running = False
        try:
            if self.ser:
                self.ser.close()
        except Exception:
            pass
        self._save_config()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = HeadbandOperatorApp(root)
    root.mainloop()
