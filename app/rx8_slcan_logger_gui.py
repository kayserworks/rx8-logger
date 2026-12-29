"""RX-8 desktop gs_usb / SLCAN recorder and offline CAN player (Python 3.10+)."""
from __future__ import annotations

import argparse
import csv
import math
import queue
import shutil
import tempfile
import threading
import time
from bisect import bisect_left
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from rx8.model import (CanFrame, TelemetryState, TelemetrySnapshot, SNAPSHOT_FIELDS,
                         snapshot_row)
from rx8.recording import X1_HEADER, iter_frames, parse_slcan, recording_start
from rx8.live import capture
from rx8.panel import FuelPanel, X1Panel, fuel_mode
from rx8.obd import parse_obd

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = list_ports = None

PASSIVE = "CAN受信のみ"
DIAGNOSTIC = "CAN受信 ＋ OBD診断"
SIMULATION = "OBD_simulation_20s.csv"
X1_DEMO = "X1_simulation_12s.csv"

GS_USB = "SH-C31G / gs_usb"
SLCAN = "USB Serial / SLCAN"
SPEEDS = ("0.25", "0.5", "1", "2", "4", "8", "16")
SPAN_OPTIONS = {
    "1 min": 60,
    "5 min": 5 * 60,
    "10 min": 10 * 60,
    "30 min": 30 * 60,
    "1 h": 60 * 60,
    "3 h": 3 * 60 * 60,
    "6 h": 6 * 60 * 60,
    "12 h": 12 * 60 * 60,
}

THEMES = {
    "dark": {
        "window_bg": "#1b1d21",
        "panel_bg": "#24272e",
        "text": "#f0f0f0",
        "muted": "#a8a8a8",
        "grid": "#3b4049",
        "accent": "#4fc3f7",
        "accent2": "#8bc34a",
        "accent3": "#ffb74d",
        "accent4": "#ff6b6b",
        "accent5": "#c792ea",
        "accent6": "#ffd54f",
    },
    "light": {
        "window_bg": "#f3f5f8",
        "panel_bg": "#ffffff",
        "text": "#20242a",
        "muted": "#60656d",
        "grid": "#d6dbe4",
        "accent": "#1e88e5",
        "accent2": "#43a047",
        "accent3": "#fb8c00",
        "accent4": "#e53935",
        "accent5": "#8e24aa",
        "accent6": "#f9a825",
    },
}


# ============================================================
# Dataclasses / helpers
# ============================================================
def format_slcan(frame: CanFrame) -> str:
    if frame.is_x1_summary:
        return "#X1  7E8  " + frame.data.hex(" ").upper()
    if frame.is_error or frame.is_fd:
        flag = "ERROR" if frame.is_error else "FD"
        return f"#{flag} {frame.can_id:X} {frame.data.hex().upper()}"
    kind = "r" if frame.is_remote else "t"
    kind = kind.upper() if frame.is_extended else kind
    width = 8 if frame.is_extended else 3
    return f"{kind}{frame.can_id:0{width}X}{len(frame.data):X}{frame.data.hex().upper()}"


def display(value, fmt=""):
    if value is None:
        return "--"
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    return format(value, fmt)


def local_stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).isoformat(sep=" ", timespec="microseconds")


class SharedState:
    """Per-run state. Only the reader mutates it while recording."""

    def __init__(self) -> None:
        self.decoder = TelemetryState()
        self.rows: list[TelemetrySnapshot] = []
        self.lock = threading.Lock()
        self.first_ts: float | None = None
        self.last_ts: float | None = None
        self.count = 0
        self.tx = 0
        self.obd_rx = 0
        self.x1_rows: list[tuple[TelemetrySnapshot, bytes]] = []
        self.summary_only = False
        self.pids = frozenset()
        self.messages: deque[str] = deque(maxlen=400)
        self.raw = tempfile.TemporaryFile(mode="w+", encoding="utf-8-sig", newline="")
        self.writer = csv.writer(self.raw)
        self.writer.writerow(["absolute_time", "relative_seconds", "data", "channel"])

    def record(self, ts: float, text: str, frame: CanFrame | None, live_channel: str = "") -> None:
        if self.first_ts is None:
            self.first_ts = ts
        rel = ts - self.first_ts
        if frame is not None and frame.is_x1_summary:
            self.summary_only = True
        elif live_channel:
            self.writer.writerow([local_stamp(ts), f"{rel:.6f}", text, live_channel])
        if frame is not None:
            if frame.channel == "tx":
                self.tx += 1
            elif frame.channel == "can0" and frame.can_id == 0x7E8:
                reply = parse_obd(frame)
                if reply is not None:
                    self.obd_rx += 1
                    self.pids = self.pids.union([reply[0]])
        prefix = ("TX  " if live_channel == "tx" else "RX  ") if live_channel else ""
        self.messages.append(f"{rel:11.3f}s   {prefix}{text}")
        self.count += 1
        self.last_ts = ts
        if frame is None:
            return
        event = self.decoder.ingest(frame)
        if event is None:
            return
        latest, payload = event
        # Keep every complete response, even when a CAN sample was just saved.
        with self.lock:
            if payload is not None:
                self.obd_rx += 1
                self.pids = self.pids.union((0x0C, 0x0D, 0x05, 0x10, 0x3C))
                self.x1_rows.append((latest, payload))
            if payload is not None or not self.rows or ts - self.rows[-1].timestamp >= 0.099999:
                self.rows.append(latest)

    def x1_recent(self):
        with self.lock:
            return [entry for entry, _ in self.x1_rows[-512:]], len(self.x1_rows)

    def save_x1(self, path: Path) -> None:
        """Replayable events, separate from the regular CAN snapshot export."""
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            out = csv.writer(file)
            out.writerow(X1_HEADER)
            for s, data in self.x1_rows:
                elapsed = f"{s.timestamp - self.first_ts:.6f}"
                cat = round(s.obd_cat1_c * 10 + 400).to_bytes(2, "big")
                out.writerow(["", local_stamp(s.timestamp), elapsed, elapsed,
                              f"{s.obd_cat1_c:.1f}", int(s.obd_coolant_c), f"{s.obd_rpm:.2f}",
                              int(s.obd_speed_kph), f"{s.obd_maf_g_s:.2f}",
                              cat.hex(" ").upper(), data.hex(" ").upper()])

    def history(self, seconds: float | None = None) -> list[TelemetrySnapshot]:
        with self.lock:
            if not self.rows or seconds is None:
                return self.rows.copy()
            offset = bisect_left(self.rows, self.rows[-1].timestamp - seconds,
                                 key=lambda sample: sample.timestamp)
            return self.rows[offset:]

    def save_decoded(self, path: Path) -> None:
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            out = csv.writer(file)
            out.writerow(["absolute_time", "relative_seconds", *SNAPSHOT_FIELDS])
            for entry in self.history():
                elapsed = entry.timestamp - self.first_ts
                out.writerow([local_stamp(entry.timestamp), f"{elapsed:.6f}", *snapshot_row(entry)])

    def save_raw(self, path: Path) -> None:
        # Called only after the reader stops. Streaming avoids keeping a full
        # drive's raw text or a second copy of the source in memory.
        self.raw.seek(0)
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            shutil.copyfileobj(self.raw, file)


class DashboardCanvas(tk.Canvas):
    def __init__(self, master: tk.Misc, app: "RX8App") -> None:
        super().__init__(master, highlightthickness=0)
        self.app = app
        self.theme_name = "dark"
        self.configure(bg="#05080d")
        self.bind("<Configure>", lambda e: self.redraw())

    def apply_theme(self, theme_name: str) -> None:
        self.theme_name = theme_name
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        snap = self.app.snapshot()
        is_dark = self.theme_name == "dark"

        bg = "#05080d" if is_dark else "#eef5ff"
        panel_bg = "#07111c" if is_dark else "#f8fbff"
        text_main = "#f8fbff" if is_dark else "#0a1320"
        text_muted = "#7f93aa" if is_dark else "#5d728c"
        cyan = "#27ddff" if is_dark else "#0c8fd8"
        cyan2 = "#5be8ff" if is_dark else "#3ab1eb"
        blue = "#4f7bff" if is_dark else "#4b66e8"
        magenta = "#f16bff" if is_dark else "#d94ddb"
        red = "#ff2a2a" if is_dark else "#e53c3c"
        green = "#38f47b" if is_dark else "#1ea955"
        line_dim = "#12324a" if is_dark else "#c9d9ea"
        red_zone_fill = "#450000" if is_dark else "#ffd6d6"

        self.configure(bg=bg)
        w = max(self.winfo_width(), 800)
        h = max(self.winfo_height(), 520)

        self.create_rectangle(0, 0, w, h, fill=bg, outline="")
        summary = self.app.state.summary_only
        rpm = snap.obd_rpm if summary else snap.rpm
        speed = snap.obd_speed_kph if summary else snap.speed_kph
        self._draw_top_bar(w, bg, line_dim, cyan2, blue, magenta, red, rpm)

        cx = w * 0.50
        cy = h * 0.455
        radius = min(w * 0.214, h * 0.321)
        gear = snap.gear

        for width, color in [(28, "#081521" if is_dark else "#d8e9f8"), (22, "#0b1826" if is_dark else "#e8f1f8")]:
            self.create_oval(cx-radius-width*0.25, cy-radius-width*0.25,
                             cx+radius+width*0.25, cy+radius+width*0.25,
                             outline=color, width=1)

        bbox = (cx - radius, cy - radius, cx + radius, cy + radius)
        self.create_arc(bbox, start=140, extent=155, style=tk.ARC, outline=cyan, width=10)
        self.create_arc(bbox, start=345, extent=55, style=tk.ARC, outline=blue, width=10)
        self.create_arc(bbox, start=40, extent=85, style=tk.ARC, outline=magenta, width=10)
        self.create_arc(bbox, start=325, extent=70, style=tk.ARC, outline=red, width=14)

        inner_bbox = (cx - radius + 18, cy - radius + 18, cx + radius - 18, cy + radius - 18)
        self.create_arc(inner_bbox, start=140, extent=170, style=tk.ARC, outline=line_dim, width=1)
        self.create_arc(inner_bbox, start=320, extent=80, style=tk.ARC, outline=line_dim, width=1)

        self.create_arc((cx-radius+30, cy-radius+30, cx+radius-30, cy+radius-30),
                        start=325, extent=70, style=tk.PIESLICE,
                        fill=red_zone_fill, outline="")

        self._draw_rpm_ticks(cx, cy, radius, text_main, text_muted, cyan, red)
        self._draw_rpm_needle(cx, cy, radius, rpm, blue, cyan2)

        font = "Helvetica"
        speed_text = display(speed, ".0f")
        self.create_text(cx, cy - radius * 0.05, text=speed_text, fill=text_main,
                         font=(font, -int(radius * 0.46), "bold"))
        self.create_text(cx, cy + radius * 0.20, text="km/h", fill=text_muted,
                         font=(font, -int(radius * 0.115), "bold"))
        self.create_text(cx, cy - radius * 0.40, text=f"{display(rpm, '.0f')} rpm", fill=text_muted,
                         font=(font, -int(radius * 0.113), "bold"))
        self._neon_box(cx - radius * 0.36, cy + radius * 0.34,
                       cx + radius * 0.36, cy + radius * 0.68,
                       outline=cyan, fill=panel_bg, chamfer=12, width=2)
        self.create_text(cx - radius * 0.16, cy + radius * 0.51, text=gear, fill=text_main,
                         font=(font, -int(radius * 0.275), "bold"))
        self.create_text(cx + radius * 0.12, cy + radius * 0.50,
                         text="GEAR\nEST", fill=text_muted, justify="center",
                         font=(font, -int(radius * 0.083), "bold"))
        cards = [
            ("COOLANT", display(snap.coolant_c, ".0f"), "°C", "0x420  /  B0", cyan),
            ("INTAKE  ·  EST", display(snap.iat_est_c, ".0f"), "°C", "0x250  /  B3", cyan),
            ("STEERING  ·  RAW", display(snap.steering_raw), "", "0x081  /  B2–3", cyan),
            ("BRAKE", display(snap.brake), "", "0x212  /  B5.3", red if snap.brake else cyan),
            ("PARK  ·  EST", display(snap.park_est), "", "0x212  /  B4.6", red if snap.park_est else cyan),
            ("TRIP  ·  EST", display(snap.trip_est_m, ".0f"), "m", "0x420  /  B1", cyan),
        ]
        if self.app.state.x1_rows:
            cards[0] = ("COOLANT", display(snap.obd_coolant_c, ".0f"), "°C", "OBD   /   05", cyan)
            cards[1] = ("CAT  ·  B1S1", display(snap.obd_cat1_c, ".1f"), "°C", "OBD   /   3C", magenta)
            cards[2] = ("AIR FLOW", display(snap.obd_maf_g_s, ".2f"), "g/s", "OBD   /   10", cyan)
            cards[4] = ("RPM", display(snap.obd_rpm, ".2f"), "rpm", "OBD   /   0C", cyan)
            cards[5] = ("SPEED", display(snap.obd_speed_kph, ".0f"), "km/h", "OBD   /   0D", cyan)
        elif self.app.show_obd_meter():
            cards[1] = ("CAT  ·  B1S1", display(snap.obd_cat1_c, ".1f"), "°C", "OBD   /   3C", magenta)
            cards[2] = ("A/F RATIO", display(snap.obd_afr, ".2f"), "", "LAMBDA  x  14.7", cyan)
            cards[4] = ("FRONT O2", display(snap.obd_o2_front_ma, "+.3f"), "mA", "OBD   /   34", cyan)
            if snap.obd_o2_front_ma is None and snap.obd_o2_front_v is not None:
                cards[4] = ("FRONT O2", display(snap.obd_o2_front_v, ".3f"), "V", "OBD   /   24, 14", cyan)
            cards[5] = ("REAR O2", display(snap.obd_o2_rear_v, ".3f"), "V", "OBD   /   15", cyan)
        for idx, (label, val, unit, note, color) in enumerate(cards):
            x0 = 0.04 if idx < 3 else 0.76
            y0 = 0.155 + 0.215 * (idx % 3)
            self._draw_card(w*x0, h*y0, w*(x0+0.20), h*(y0+0.182), label, val,
                            unit, color, panel_bg, text_main, text_muted, note)

        for i, byte in enumerate((0, 2, 4, 6)):
            x = w * (0.155 + i * 0.23)
            value = display(getattr(snap, f"wheel_b{byte}_kph"), ".2f")
            self.create_text(x, h*0.83, text=f"B{byte}   {value} km/h", fill=cyan2,
                             font=("Helvetica", -int(min(h*0.023, w*0.017)), "bold"))
        status_y0 = h * 0.89
        self._neon_box(w * 0.04, status_y0, w * 0.96, h * 0.97,
                       outline=line_dim, fill=panel_bg, chamfer=14, width=2)
        self.create_text(w*0.065, h*0.93, anchor="w", text=self.app.status_var.get()[:28],
                         fill=green if self.app.active else text_muted,
                         font=("Yu Gothic UI", -int(min(h*0.026,w*.016)), "bold"))
        self.create_text(w*0.935, h*0.93, anchor="e", text=self.app.clock_var.get(),
                         fill=text_main, font=("Helvetica", -int(h*0.025), "bold"))

    def _draw_top_bar(self, w: int, bg: str, line_dim: str, cyan2: str, blue: str, magenta: str, red: str, rpm: float | None) -> None:
        y0, y1 = 18, 56
        self._neon_box(18, y0, w - 18, y1, outline=line_dim, fill=bg, chamfer=18, width=1)
        colors = [cyan2] * 5 + [blue] * 3 + [magenta] * 3 + [red] * 2
        gap = 12
        bar_w = (w - 110 - gap * (len(colors) - 1)) / len(colors)
        x = 36
        for idx, color in enumerate(colors):
            if rpm is None or rpm < (idx + 1) * 9000 / len(colors):
                color = line_dim
            self.create_rectangle(x, y0 + 10, x + bar_w, y1 - 10, outline=color, fill=color, width=1)
            x += bar_w + gap

    def _draw_rpm_ticks(self, cx: float, cy: float, radius: float,
                        text_main: str, text_muted: str, cyan: str, red: str) -> None:
        start_deg = 225
        end_deg = -45
        total = start_deg - end_deg
        for i in range(0, 111):
            frac = i / 110.0
            angle_deg = start_deg - total * frac
            angle = math.radians(angle_deg)
            outer = radius - 4
            is_major = (i % 10 == 0)
            inner = outer - (26 if is_major else 12)
            color = red if frac >= 0.72 else (cyan if frac <= 0.45 and is_major else text_muted)
            width = 4 if is_major else 1
            x1 = cx + inner * math.cos(angle)
            y1 = cy - inner * math.sin(angle)
            x2 = cx + outer * math.cos(angle)
            y2 = cy - outer * math.sin(angle)
            self.create_line(x1, y1, x2, y2, fill=color, width=width)

        for val in range(0, 12):
            frac = val / 11.0
            angle_deg = start_deg - total * frac
            angle = math.radians(angle_deg)
            tx = cx + (radius * 0.745) * math.cos(angle)
            ty = cy - (radius * 0.745) * math.sin(angle)
            color = red if val >= 8 else text_main
            self.create_text(tx, ty, text=str(val), fill=color,
                             font=("Helvetica", -int(radius * 0.113), "bold"))

    def _draw_rpm_needle(self, cx: float, cy: float, radius: float,
                         rpm: Optional[float], blue: str, cyan2: str) -> None:
        if rpm is None:
            return
        rpm = max(0.0, min(11000.0, rpm))
        frac = rpm / 11000.0
        start_deg = 225
        end_deg = -45
        angle_deg = start_deg - (start_deg - end_deg) * frac
        angle = math.radians(angle_deg)
        x1 = cx + radius * 0.83 * math.cos(angle)
        y1 = cy - radius * 0.83 * math.sin(angle)
        x2 = cx + (radius + 6) * math.cos(angle)
        y2 = cy - (radius + 6) * math.sin(angle)
        self.create_line(x1, y1, x2, y2, fill=cyan2, width=9, capstyle="round")
        self.create_line(x1, y1, x2, y2, fill=blue, width=4)

    def _draw_card(self, x0: float, y0: float, x1: float, y1: float,
                   title: str, value: str, unit: str, outline: str,
                   fill: str, text_main: str, text_muted: str, note: str) -> None:
        self._neon_box(x0, y0, x1, y1, outline=outline, fill=fill, chamfer=18, width=2)
        x, h, w = (x0+x1)/2, y1-y0, x1-x0
        value_text = f"{value} {unit}".strip()
        self.create_text(x, y0+h*0.20, text=title, fill=outline,
                         font=("Helvetica", -int(min(h*0.14, w*0.083)), "bold"))
        self.create_text(x, y0+h*0.51, text=value_text, fill=text_main,
                         font=("Helvetica", -int(min(h*0.34, w*1.27/len(value_text))), "bold"))
        self.create_text(x, y0+h*0.84, text=note, fill=text_muted,
                         font=("Helvetica", -int(min(h*0.115, w*0.066)), "bold"))

    def _neon_box(self, x0: float, y0: float, x1: float, y1: float,
                  outline: str, fill: str, chamfer: float = 16, width: int = 2) -> None:
        pts = [
            x0 + chamfer, y0, x1 - chamfer, y0, x1, y0 + chamfer,
            x1, y1 - chamfer, x1 - chamfer, y1, x0 + chamfer, y1,
            x0, y1 - chamfer, x0, y0 + chamfer
        ]
        self.create_polygon(pts, smooth=False, fill=fill, outline=outline, width=max(width + 2, 3), stipple="gray50")
        self.create_polygon(pts, smooth=False, fill=fill, outline=outline, width=width)


class MeterWindow(tk.Toplevel):
    def __init__(self, master: tk.Tk, app: "RX8App") -> None:
        super().__init__(master)
        self.app = app
        self.title("RX-8 リアルタイムメーター")
        self.geometry("1100x680")
        self.minsize(800, 520)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.dashboard = DashboardCanvas(self, app)
        self.dashboard.pack(fill=tk.BOTH, expand=True)

        self.apply_theme(self.app.theme_var.get())
        self.after(100, self.refresh)

    def apply_theme(self, theme_name: str) -> None:
        self.dashboard.apply_theme(theme_name)

    def refresh(self) -> None:
        if not self.winfo_exists():
            return
        self.dashboard.redraw()
        self.after(100, self.refresh)

    def _on_close(self) -> None:
        self.app.meter_window = None
        self.destroy()


class TrendWindow(tk.Toplevel):
    def __init__(self, master: tk.Tk, app: "RX8App") -> None:
        super().__init__(master)
        self.app = app
        self.title("RX-8 リアルタイム波形")
        self.geometry("1100x680")
        self.minsize(800, 520)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.span_var = tk.StringVar(value="5 min")
        self.theme_var = tk.StringVar(value=self.app.theme_var.get())
        self._canvas_map: list[tuple[tk.Canvas, str, str, str]] = []

        top = ttk.Frame(self, padding=10)
        top.pack(fill=tk.BOTH, expand=True)

        control = ttk.Frame(top)
        control.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(control, text="表示幅").pack(side=tk.LEFT)
        ttk.Combobox(control, textvariable=self.span_var, values=list(SPAN_OPTIONS.keys()), width=10, state="readonly").pack(side=tk.LEFT, padx=(6, 12))
        ttk.Label(control, text="テーマ").pack(side=tk.LEFT)
        ttk.Combobox(control, textvariable=self.theme_var, values=["dark", "light"], width=8, state="readonly").pack(side=tk.LEFT, padx=(6, 12))
        ttk.Button(control, text="テーマ反映", command=self.apply_theme_from_control).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(control, text="波形データCSV保存", command=self.save_decoded_csv).pack(side=tk.LEFT)

        self.group = tk.StringVar(value="X1" if app.state.x1_rows else "OBD" if app.show_obd_meter() else "走行")
        group_box = ttk.Combobox(control, textvariable=self.group, values=("走行","X1","OBD","燃料補正"),
                                 width=10, state="readonly")
        group_box.pack(side=tk.RIGHT)
        group_box.bind("<<ComboboxSelected>>", self.switch_group)
        grid = ttk.Frame(top)
        grid.pack(fill=tk.BOTH, expand=True)
        for r in range(3):
            grid.rowconfigure(r, weight=1)
        for c in range(2):
            grid.columnconfigure(c, weight=1)

        self.speed_canvas = self._make_panel(grid, 0, 0, "速度", "km/h", "speed_kph")
        self.rpm_canvas = self._make_panel(grid, 0, 1, "回転数", "rpm", "rpm")
        self.coolant_canvas = self._make_panel(grid, 1, 0, "水温", "°C", "coolant_c")
        self.intake_canvas = self._make_panel(grid, 1, 1, "吸気温推定", "°C", "iat_est_c")
        self.gear_canvas = self._make_panel(grid, 2, 0, "ギア推定", "gear", "gear")
        self.brake_canvas = self._make_panel(grid, 2, 1, "フットブレーキ", "0/1", "brake")

        self._groups = {
            "走行": (("速度","km/h","speed_kph"), ("回転数","rpm","rpm"),
                   ("水温","°C","coolant_c"), ("吸気温推定","°C","iat_est_c"),
                   ("ギア推定","gear","gear"), ("フットブレーキ","0/1","brake")),
            "X1": (("触媒 B1S1","°C","obd_cat1_c"), ("吸入空気量","g/s","obd_maf_g_s"),
                   ("冷却水温","°C","obd_coolant_c"), ("回転数","rpm","obd_rpm"),
                   ("車速","km/h","obd_speed_kph"), ("応答からの経過","ms","obd_age_10_ms")),
            "OBD": (("触媒 B1S1","°C","obd_cat1_c"), ("空燃比 AFR","λ × 14.7","obd_afr"),
                    ("前側 λ","実測","obd_lambda"), ("目標 λ","指令","obd_target_lambda"),
                    ("前側 O₂","mA","obd_o2_front_ma"), ("後側 O₂","V","obd_o2_rear_v")),
            "燃料補正": (("短期補正候補  240 B4","%","stft_est_pct"), ("短期補正  01 06","%","obd_stft_pct"),
                       ("長期補正候補  240 B5","%","ltft_est_pct"), ("長期補正  01 07","%","obd_ltft_pct"),
                       ("負荷候補  240 B2","%","load_est_pct"), ("負荷  01 04","%","obd_load_pct")),
        }
        self.switch_group()
        self.apply_theme(self.theme_var.get())
        self.after(200, self.refresh)

    def switch_group(self, event=None):
        for i, (title, unit, key) in enumerate(self._groups[self.group.get()]):
            canvas, _, _, color = self._canvas_map[i]
            canvas.master.configure(text=f"{title} [{unit}]")
            self._canvas_map[i] = (canvas, key, title, color)

    def _make_panel(self, parent: tk.Widget, row: int, col: int, title: str, unit: str, key: str) -> tk.Canvas:
        frame = ttk.LabelFrame(parent, text=f"{title} [{unit}]", padding=6)
        frame.grid(row=row, column=col, sticky="nsew", padx=8, pady=8)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        canvas = tk.Canvas(frame, width=20, height=20, highlightthickness=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        color_key = {
            "speed_kph": "accent",
            "rpm": "accent2",
            "coolant_c": "accent3",
            "iat_est_c": "accent4",
            "gear": "accent5",
            "brake": "accent6",
        }[key]
        self._canvas_map.append((canvas, key, title, color_key))
        return canvas

    def apply_theme_from_control(self) -> None:
        self.app.theme_var.set(self.theme_var.get())
        self.app.apply_theme_all()

    def apply_theme(self, theme_name: str) -> None:
        self.theme_var.set(theme_name)
        c = THEMES[theme_name]
        self.configure(bg=c["window_bg"])
        for canvas, _, _, _ in self._canvas_map:
            canvas.configure(bg=c["panel_bg"])

    def save_decoded_csv(self) -> None:
        self.app.save_csv(decoded=True)

    def refresh(self) -> None:
        if not self.winfo_exists():
            return
        visible = self.app.state.history(SPAN_OPTIONS[self.span_var.get()])
        for canvas, key, title, color_key in self._canvas_map:
            self._draw_series(canvas, visible, key, title, THEMES[self.theme_var.get()][color_key])
        self.after(250, self.refresh)

    def _draw_series(self, canvas: tk.Canvas, rows: list[TelemetrySnapshot], key: str, title: str, line_color: str) -> None:
        c = THEMES[self.theme_var.get()]
        canvas.delete("all")
        w = max(canvas.winfo_width(), 40)
        h = max(canvas.winfo_height(), 40)
        left, top, right, bottom = 46, 12, w - 10, h - 24
        plot_w = max(10, right - left)
        plot_h = max(10, bottom - top)

        canvas.create_rectangle(left, top, right, bottom, outline=c["grid"])
        for i in range(1, 5):
            y = top + plot_h * i / 5.0
            canvas.create_line(left, y, right, y, fill=c["grid"], dash=(3, 3))

        if not rows:
            canvas.create_text(w / 2, h / 2, text=f"{title}: データなし", fill=c["muted"], font=("Yu Gothic UI", 12, "bold"))
            return

        if key == "gear":
            values = [float(r.gear) if r.gear in ("1", "2", "3", "4", "5", "6") else None for r in rows]
        else:
            values = [getattr(r, key) for r in rows]

        vals = [v for v in values if v is not None]
        if not vals:
            canvas.create_text(w / 2, h / 2, text=f"{title}: 未確定", fill=c["muted"], font=("Yu Gothic UI", 12, "bold"))
            return

        # 描画点を間引く
        step = max(1, len(vals) // max(120, plot_w // 3))

        ts0 = rows[0].timestamp
        ts1 = rows[-1].timestamp
        span = max(1e-6, ts1 - ts0)
        vmin = min(vals)
        vmax = max(vals)
        if abs(vmax - vmin) < 1e-6:
            vmax += 1.0
            vmin -= 1.0

        if key == "gear":
            vmin, vmax = 0.5, 6.5

        def x_map(ts: float) -> float:
            return left + (ts - ts0) / span * plot_w

        def y_map(val: float) -> float:
            return bottom - (val - vmin) / (vmax - vmin) * plot_h

        # Split the waveform at missing data and capture gaps.
        points = []
        prev = None
        for index, (row, value) in enumerate(zip(rows, values)):
            if value is None or (prev is not None and row.timestamp - prev > .35):
                if len(points) >= 4:
                    canvas.create_line(*points, fill=line_color, width=2)
                points = []
            prev = row.timestamp
            if value is not None and (not points or index % step == 0 or index == len(rows)-1):
                points.extend([x_map(row.timestamp), y_map(value)])
        if len(points) >= 4:
            canvas.create_line(*points, fill=line_color, width=2)
        precision = ".3f" if "lambda" in key or "o2_" in key else ".2f" if key in ("obd_afr", "obd_maf_g_s", "obd_rpm") else ".1f"
        # ラベル
        canvas.create_text(left + 4, top + 4, anchor="nw", text=f"max {max(vals):{precision}}", fill=c["muted"], font=("Consolas", 10))
        canvas.create_text(left + 4, bottom - 2, anchor="sw", text=f"min {min(vals):{precision}}", fill=c["muted"], font=("Consolas", 10))
        canvas.create_text(right - 4, bottom + 2, anchor="se", text=f"{int(span)} s", fill=c["muted"], font=("Consolas", 10))
        canvas.create_text(right - 4, top + 4, anchor="ne", text=f"last {display(values[-1], precision)}", fill=c["text"], font=("Consolas", 10, "bold"))

    def _on_close(self) -> None:
        self.app.trend_window = None
        self.destroy()


# ============================================================
# Main app
# ============================================================
class RX8App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("RX-8  /  CAN Logger   ·   Windows  v0.3.1")
        self.root.geometry("1140x700")
        self.root.minsize(980, 610)
        self.root.bind("<space>", self.on_space_key)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.state = SharedState()
        self.stop_event = threading.Event()
        self.paused = threading.Event()
        self.events: queue.SimpleQueue[tuple[str, object]] = queue.SimpleQueue()
        self.reader_thread: threading.Thread | None = None
        self.saving = False
        self.serial_port = None
        self.active = False
        self.mode = ""
        self.source: Path | None = None
        self.speed = 1.0
        self.next_sample_in = 0.0
        self.replay_time = None
        self.x1_detected = False
        self.has_unsaved = False

        self.live_mode = tk.StringVar(value=PASSIVE)
        self.session_obd = False
        self.obd_details = "まだ測定を開始していない"
        self.obd_note = tk.StringVar(value="LUFI X1 を接続するときは「CAN受信のみ」　｜　USB なしで試すには「X1模擬」")
        self.adapter_var = tk.StringVar(value=GS_USB)
        self.port_var = tk.StringVar()
        self.baud_var = tk.StringVar(value="115200")
        self.can_bitrate_var = tk.StringVar(value="500000")
        self.speed_var = tk.StringVar(value="1")
        self.source_var = tk.StringVar(value="生ログ / X1 CSV を選択")
        self.status_var = tk.StringVar(value="停止中")
        self.clock_var = tk.StringVar(value="0.0 s   /   0")
        self.auto_scroll_var = tk.BooleanVar(value=True)
        self.hex_fallback_var = tk.BooleanVar(value=False)
        self.slcan_init_var = tk.BooleanVar(value=True)
        self.slcan_listen_only_var = tk.BooleanVar(value=True)
        self.theme_var = tk.StringVar(value="dark")
        self.summary_var = tk.StringVar()
        self.detail_var = tk.StringVar()
        self.meter_window: MeterWindow | None = None
        self.trend_window: TrendWindow | None = None
        self.style = ttk.Style(self.root)
        if "clam" in self.style.theme_names():
            self.style.theme_use("clam")
        self._build_ui()
        self.refresh_ports()
        self.apply_theme_all()
        self._set_controls()
        self.process_queue()

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)
        player = ttk.LabelFrame(outer, text="CSV再生  /  USB接続不要", padding=8)
        player.pack(fill=tk.X)
        self.open_button = ttk.Button(player, text="CSVを開く", command=self.choose_csv)
        self.open_button.pack(side=tk.LEFT)
        self.demo_button = ttk.Button(player, text="CAN模擬 30秒", command=self.start_demo)
        self.demo_button.pack(side=tk.LEFT, padx=(6, 0))
        self.mock_button = ttk.Button(player, text="OBD模擬", command=self.start_simulation)
        self.mock_button.pack(side=tk.LEFT, padx=(6,0))
        self.x1_button = ttk.Button(player, text="X1模擬", command=lambda: self.start_replay(
            Path(__file__).resolve().parent.parent / "samples" / X1_DEMO))
        self.x1_button.pack(side=tk.LEFT, padx=(6,0))
        self.play_button = ttk.Button(player, text="再生", command=self.toggle_play)
        self.play_button.pack(side=tk.LEFT, padx=6)
        ttk.Label(player, text="倍率").pack(side=tk.LEFT, padx=(6, 4))
        self.speed_box = ttk.Combobox(player, values=SPEEDS, textvariable=self.speed_var,
                                      state="readonly", width=6)
        self.speed_box.pack(side=tk.LEFT)
        self.speed_box.bind("<<ComboboxSelected>>", self._change_speed)
        ttk.Label(player, textvariable=self.source_var).pack(side=tk.LEFT, padx=(14, 0))

        live = ttk.LabelFrame(outer, text="ライブ記録  /  モード変更は停止中のみ", padding=8)
        live.pack(fill=tk.X, pady=(8, 0))
        selector = ttk.Frame(live)
        selector.pack(fill=tk.X)
        self.adapter_box = ttk.Combobox(selector, textvariable=self.adapter_var,
                                        values=(GS_USB, SLCAN), state="readonly", width=22)
        self.adapter_box.pack(side=tk.LEFT)
        self.adapter_box.bind("<<ComboboxSelected>>", lambda _: self._set_controls())
        self.mode_box = ttk.Combobox(selector, textvariable=self.live_mode, values=(PASSIVE, DIAGNOSTIC),
                                     state="readonly", width=23)
        self.mode_box.pack(side=tk.LEFT, padx=(8,0))
        self.mode_box.bind("<<ComboboxSelected>>", lambda _: self._set_controls())
        self.live_note = ttk.Label(selector, font=("Yu Gothic UI", -14, "bold"))
        self.live_note.pack(side=tk.LEFT, padx=8)
        self.start_button = ttk.Button(selector, text="ログ開始", command=self.start_logging)
        self.start_button.pack(side=tk.RIGHT)
        self.port_row = port = ttk.Frame(live)
        port.columnconfigure(1, weight=1)
        ttk.Label(port, text="ポート").grid(row=0, column=0, sticky="w")
        self.port_combo = ttk.Combobox(port, textvariable=self.port_var, width=21, state="readonly")
        self.port_combo.grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(port, text="更新", command=self.refresh_ports).grid(row=0, column=2)
        ttk.Label(port, text="Baud").grid(row=0, column=3, padx=(14, 4))
        ttk.Combobox(port, textvariable=self.baud_var, width=9, state="readonly",
                     values=["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"]).grid(row=0, column=4)
        ttk.Label(port, text="CAN bps").grid(row=0, column=5, padx=(14, 4))
        ttk.Combobox(port, textvariable=self.can_bitrate_var, width=9, state="readonly",
                     values=list(BITRATE_MAP)).grid(row=0, column=6)
        checks = ttk.Frame(port)
        checks.grid(row=1, column=0, columnspan=8, sticky="w", pady=(6, 0))
        for label, variable in (("SLCAN初期化", self.slcan_init_var), ("Listen Only", self.slcan_listen_only_var),
                                ("非UTFはHEX表示", self.hex_fallback_var)):
            ttk.Checkbutton(checks, text=label, variable=variable).pack(side=tk.LEFT, padx=(0, 16))
        if serial is None:
            ttk.Label(checks, text="ライブ受信には pyserial が必要").pack(side=tk.LEFT)

        actions = ttk.Frame(outer)
        actions.pack(fill=tk.X, pady=10)
        self.stop_button = ttk.Button(actions, text="停止", command=self.stop_logging)
        self.stop_button.pack(side=tk.LEFT, padx=(0, 8))
        self.raw_button = ttk.Button(actions, text="生CSV保存", command=self.save_raw_csv)
        self.raw_button.pack(side=tk.LEFT)
        self.decoded_button = ttk.Button(actions, text="換算CSV保存", command=lambda: self.save_csv(True))
        self.decoded_button.pack(side=tk.LEFT, padx=(4, 12))
        ttk.Button(actions, text="メーター", command=self.open_meter_window).pack(side=tk.LEFT)
        ttk.Button(actions, text="波形", command=self.open_trend_window).pack(side=tk.LEFT, padx=4)
        ttk.Button(actions, text="表示クリア", command=self.clear_display).pack(side=tk.LEFT)
        box = ttk.Combobox(actions, textvariable=self.theme_var, values=["dark", "light"], width=7, state="readonly")
        box.pack(side=tk.RIGHT)
        box.bind("<<ComboboxSelected>>", lambda _: self.apply_theme_all())
        ttk.Checkbutton(actions, text="プレビュー更新", variable=self.auto_scroll_var).pack(side=tk.RIGHT, padx=8)

        row = ttk.Frame(outer)
        row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(row, textvariable=self.status_var, font=("TkDefaultFont", 11, "bold")).pack(side=tk.LEFT)
        ttk.Label(row, textvariable=self.clock_var).pack(side=tk.RIGHT)
        self.info_button = ttk.Button(row, text="PID詳細", command=self.show_diagnostics)
        self.info_button.pack(side=tk.RIGHT, padx=8)
        self.summary_label = tk.Label(outer, anchor="w", textvariable=self.summary_var,
                                      font=("Yu Gothic UI", -16, "bold"), padx=10, pady=7)
        self.summary_label.pack(fill=tk.X)
        self.detail_label = tk.Label(outer, anchor="w", textvariable=self.detail_var,
                                     font=("Yu Gothic UI", -15), padx=10, pady=5)
        self.detail_label.pack(fill=tk.X)
        self.note_label = tk.Label(outer, anchor="w", textvariable=self.obd_note,
                                   font=("Yu Gothic UI", -14), padx=10, pady=4)
        self.note_label.pack(fill=tk.X)
        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill=tk.BOTH, expand=True, pady=(7,0))
        self.fuel = FuelPanel(self.tabs)
        self.tabs.add(self.fuel, text="  燃料・OBD  ")
        self.x1 = X1Panel(self.tabs, lambda: self.save_csv(True, x1=True))
        self.tabs.add(self.x1, text="  LUFI X1  /  5項目  ")
        viewer = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(viewer, text="  生ログ  /  直近2,000行・間引き表示  ")
        viewer.rowconfigure(0, weight=1)
        viewer.columnconfigure(0, weight=1)
        self.text = tk.Text(viewer, width=30, height=2, wrap="none", font="TkFixedFont", undo=False, state="disabled")
        self.text.grid(row=0, column=0, sticky="nsew")
        ybar = ttk.Scrollbar(viewer, orient="vertical", command=self.text.yview)
        ybar.grid(row=0, column=1, sticky="ns")
        xbar = ttk.Scrollbar(viewer, orient="horizontal", command=self.text.xview)
        xbar.grid(row=1, column=0, sticky="ew")
        self.text.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)

    def apply_theme_all(self) -> None:
        theme = self.theme_var.get()
        c = THEMES[theme]
        bg, panel = c["window_bg"], c["panel_bg"]
        self.root.configure(bg=bg)
        self.style.configure(".", background=bg, foreground=c["text"], bordercolor=c["grid"],
                             lightcolor=bg, darkcolor=bg, troughcolor=bg, arrowcolor=c["text"],
                             font=("Yu Gothic UI", 10))
        self.style.configure("TLabelframe.Label", foreground=c["accent"],
                             font=("Yu Gothic UI", 10, "bold"))
        self.style.configure("TButton", background=panel, padding=(7, 5), borderwidth=1)
        self.style.map("TButton", foreground=[("disabled", c["muted"]), ("active", c["accent"])],
                       background=[("disabled", bg), ("active", c["grid"])])
        self.style.configure("TCombobox", fieldbackground=panel, background=panel, padding=4)
        self.style.map("TCombobox", fieldbackground=[("readonly", panel)],
                       foreground=[("disabled", c["muted"]), ("readonly", c["text"])],
                       selectbackground=[("readonly", panel)], selectforeground=[("readonly", c["text"])])
        self.style.map("TCheckbutton", background=[("active", panel)])
        self.style.configure("TScrollbar", background=panel)
        self.style.configure("TNotebook", background=bg)
        self.style.configure("TNotebook.Tab", background=bg, padding=(9,5))
        self.style.map("TNotebook.Tab", background=[("selected", panel),("active",c["grid"])],
                       foreground=[("selected", c["accent"]),("active",c["text"])])
        self.note_label.configure(bg=panel, fg=c["accent2"])
        self.fuel.theme(c)
        self.x1.theme(c)
        self.root.option_add("*TCombobox*Listbox.background", panel)
        self.root.option_add("*TCombobox*Listbox.foreground", c["text"])
        self.text.configure(bg=c["panel_bg"], fg=c["text"], selectbackground=c["accent"],
                            selectforeground=c["panel_bg"])
        self.summary_label.configure(bg=c["panel_bg"], fg=c["accent"])
        self.detail_label.configure(bg=c["panel_bg"], fg=c["text"])
        self._set_controls()
        if self.meter_window:
            self.meter_window.apply_theme(theme)
        if self.trend_window:
            self.trend_window.apply_theme(theme)

    def refresh_ports(self) -> None:
        ports = []
        if list_ports:
            try:
                ports = [f"{p.device}  {p.description}" for p in list_ports.comports()]
            except OSError as exc:
                self.status_var.set(f"ポート取得失敗  {exc}")
        self.port_combo["values"] = ports
        if self.port_var.get() not in ports:
            self.port_var.set(ports[0] if ports else "")

    def _set_controls(self) -> None:
        idle = not (self.active or self.saving)
        playing = self.mode == "replay" and self.active
        gs = self.adapter_var.get() == GS_USB
        if gs:
            diagnostic = self.live_mode.get() == DIAGNOSTIC
            self.live_note.configure(text="送信は試験中・実車で動作不良" if diagnostic else "500 kbps   /   Listen Only   ·   X1 自動検出",
                                     foreground=THEMES[self.theme_var.get()]["accent3" if diagnostic else "accent2"])
            self.port_row.pack_forget()
        else:
            self.live_mode.set(PASSIVE)
            self.live_note.configure(text="500 kbpsのみ換算・OBD送信なし", foreground=THEMES[self.theme_var.get()]["muted"])
            self.port_row.pack(fill=tk.X, pady=(8, 0))
        self.mode_box.configure(state="readonly" if idle and gs else "disabled")
        self.adapter_box.configure(state="readonly" if idle else "disabled")
        for control, enabled in (
            (self.open_button, idle), (self.demo_button, idle), (self.mock_button, idle), (self.start_button, idle and (gs or serial is not None)),
            (self.stop_button, self.active), (self.raw_button, idle and self.mode == "live" and self.state.count),
            (self.x1_button, idle), (self.x1.save, idle and self.state.x1_rows),
            (self.decoded_button, idle and self.state.rows),
            (self.play_button, playing or (idle and self.source is not None)),
        ):
            control.configure(state="normal" if enabled else "disabled")
        for child in self.port_row.winfo_children():
            for widget in child.winfo_children() if isinstance(child, ttk.Frame) else [child]:
                if widget != self.start_button and isinstance(widget, (ttk.Button, ttk.Checkbutton, ttk.Combobox)):
                    widget.state(["!disabled" if idle else "disabled"])
        self.play_button.configure(text=("再開" if self.paused.is_set() else "一時停止") if playing else "再生")

    def on_space_key(self, event=None) -> str | None:
        if event and isinstance(event.widget, (ttk.Combobox, ttk.Button, ttk.Checkbutton)):
            return None
        if self.mode == "replay":
            self.toggle_play()
        elif self.active:
            self.stop_logging()
        else:
            self.start_logging()
        return "break"

    def _change_speed(self, event=None) -> None:
        self.speed = float(self.speed_var.get())

    def start_demo(self) -> None:
        self.start_replay(Path(__file__).resolve().parent.parent / "samples" / "sample_30s.csv")
        if self.mode == "replay" and self.active:
            self.open_meter_window()

    def start_simulation(self):
        self.start_replay(Path(__file__).resolve().parent.parent / "samples" / SIMULATION)
        if self.mode == "replay" and self.active:
            self.tabs.select(self.fuel)

    def show_obd_meter(self):
        return self.session_obd or bool(self.state.obd_rx)

    def show_diagnostics(self):
        pids = " ".join(f"{p:02X}" for p in sorted(self.state.pids)) or "なし"
        messagebox.showinfo("OBD  /  PID 詳細",
            self.obd_details + f"\n\n受信した PID（対応表を含む）　{pids}"
            + f"\nログ内の TX　{self.state.tx:,} 件　／　7E8 正常応答　{self.state.obd_rx:,} 件"
            + f"\nうち X1 形式の5項目応答　{len(self.state.x1_rows):,} 件（1応答を1件と集計）"
            + "\nX1 形式では 0C・0D・05・10・3C を取得。O₂・空燃比は含まれない。"
            + "\n\n前側は 34 → 24 → 14 の順に選択。14 は電圧のみ。"
            + "\n44 は目標 λ。AFR は 34 または 24 の λ × 14.7。"
            + "\n3C・3E は ECU が返す触媒温度。推定値の場合あり。"
            + "\n切替はログ停止後。再生時に USB への送信は行わない。", parent=self.root)

    def choose_csv(self) -> None:
        name = filedialog.askopenfilename(title="CANログを開く", filetypes=[("CSV", "*.csv"), ("All", "*")])
        if name:
            self.start_replay(Path(name))

    def toggle_play(self) -> None:
        if not self.active:
            if self.source is not None:
                self.start_replay(self.source)
            return
        if self.mode != "replay" or self.stop_event.is_set():
            return
        if self.paused.is_set():
            self.paused.clear()
            self.status_var.set("CSV再生中")
        else:
            self.paused_snapshot = self.snapshot()
            self.paused.set()
            self.status_var.set("CSV一時停止中")
        self._set_controls()

    def _ready(self) -> bool:
        if self.active or self.saving:
            return False
        return not self.has_unsaved or messagebox.askyesno(
            "未保存の受信データ", "生ログが未保存。現在の受信データを破棄して続ける？")

    def _launch(self, mode, worker, *args) -> None:
        new_state = SharedState()
        self.state.raw.close()
        self.state = new_state
        self.x1_detected = False
        self.replay_time = None
        self.next_sample_in = 0.0
        if self.tabs.select() == str(self.x1):
            self.tabs.select(self.fuel)
        self.clear_display()
        self.mode = mode
        self.active = True
        self.has_unsaved = False
        self.stop_event.clear()
        self.paused.clear()
        self._set_controls()
        if self.trend_window:
            self.trend_window.group.set("OBD" if self.session_obd else "走行")
            self.trend_window.switch_group()
        self.reader_thread = threading.Thread(target=self._run, args=(worker, *args), daemon=True)
        self.reader_thread.start()

    def _run(self, worker, *args) -> None:
        try:
            worker(*args)
            if self.mode == "live":
                done = "停止中　／　保存するログを選択" if self.state.count else "停止中"
            else:
                done = "停止中" if self.stop_event.is_set() else "CSV再生完了"
            self.events.put(("end", done))
        except Exception as exc:
            self.events.put(("end", f"記録・再生エラー　{exc}"))

    def start_replay(self, path: Path) -> None:
        if not self._ready():
            return
        self.source = Path(path)
        self.session_obd = self.source.name in (SIMULATION, X1_DEMO)
        self.obd_details = "模擬データ（実測値を含まない）" if self.session_obd else "CSV内の応答を換算。診断要求の送信なし。"
        self.live_mode.set(PASSIVE)
        self.source_var.set(self.source.name)
        self.status_var.set("CSV再生中")
        self._change_speed()
        self._launch("replay", self.replay_loop, self.source)

    def replay_loop(self, path: Path) -> None:
        first = None
        elapsed = 0.0
        previous = time.monotonic()
        for frame in iter_frames(path):
            if first is None:
                first = frame.timestamp
                if frame.is_x1_summary:
                    # Start on the first complete event but retain the original time axis.
                    self.state.first_ts = recording_start(path)
                previous = time.monotonic()
            target = frame.timestamp - first
            while not self.stop_event.is_set():
                now = time.monotonic()
                paused = self.paused.is_set()
                speed = self.speed
                if not paused:
                    elapsed += (now - previous) * speed
                previous = now
                self.replay_time = first + min(target, elapsed)
                self.next_sample_in = max(0.0, target - elapsed)
                if not paused and target <= elapsed:
                    break
                self.stop_event.wait(.02 if paused else min(.02, (target-elapsed)/speed))
            if self.stop_event.is_set():
                return
            self.state.record(frame.timestamp, f"{frame.channel:<6}  {format_slcan(frame)}", frame)

    def start_logging(self) -> None:
        if not self._ready():
            return
        if self.adapter_var.get() == GS_USB:
            diagnostic = self.live_mode.get() == DIAGNOSTIC
            if diagnostic and not messagebox.askokcancel(
                    "OBD 読み出しを開始",
                    "試験中の送信機能は実車で正常に動作していない。\n"
                    "LUFI X1 との併用時はキャンセルして「CAN受信のみ」を選択。\n\n"
                    "停車中に操作し、他の診断機器を外してから開始。\n"
                    "SH-C31G を通常モードに切り替え、500 kbps の HS-CAN に\n"
                    "対応 PID と現在値の読み出し要求を送信する。\n\n"
                    "送信先 7DF ／ Mode 01 ／ 最大 10 要求毎秒\n"
                    "停止後は「CAN受信のみ」に戻る。", default="cancel", parent=self.root):
                return
            self.session_obd = diagnostic
            self.obd_details = "接続待ち"
            if diagnostic:
                self.tabs.select(self.fuel)
            self.status_var.set("gs_usb 接続中")
            self._launch("live", self.gs_usb_loop, diagnostic)
            return
        if serial is None:
            messagebox.showwarning("SLCAN", "SLCANの使用には pyserial が必要")
            return
        name = self.port_var.get().split(" ")[0]
        if not name:
            messagebox.showwarning("SLCAN", "シリアルポートを選択してね")
            return
        self.session_obd = False
        self.obd_details = "SLCAN　診断要求の送信なし"
        bitrate = int(self.can_bitrate_var.get())
        self.initialized = self.slcan_init_var.get()
        try:
            self.serial_port = serial.Serial(port=name, baudrate=int(self.baud_var.get()),
                                             timeout=0.04, write_timeout=1.0)
            if self.initialized:
                self.init_slcan(bitrate, self.slcan_listen_only_var.get())
            self.status_var.set(f"SLCAN  {name}   {bitrate} bps" + ("   RAWのみ" if bitrate != 500000 else ""))
            self._launch("live", self.read_loop, self.serial_port, self.hex_fallback_var.get(),
                         "can0" if bitrate == 500000 else "can1")
        except Exception as exc:
            self.close_serial()
            messagebox.showerror("開始エラー", str(exc))

    def gs_usb_loop(self, diagnostic=False) -> None:
        def record(frame):
            self.state.record(frame.timestamp, format_slcan(frame), frame, frame.channel)

        def status(title, details):
            self.events.put(("connected", (title, details)))

        capture(diagnostic, self.stop_event, record, status)

    def init_slcan(self, bitrate: int, listen: bool) -> None:
        port = self.serial_port
        port.reset_input_buffer()
        port.reset_output_buffer()
        for cmd in ("C", BITRATE_MAP[bitrate], "L" if listen else "O"):
            port.write((cmd + "\r").encode("ascii"))
            port.flush()
            time.sleep(0.05)

    def read_loop(self, port, hex_fallback: bool, channel: str) -> None:
        pending = bytearray()
        while not self.stop_event.is_set():
            raw = port.read(min(4096, port.in_waiting or 1))
            if not raw:
                continue
            pending.extend(raw.replace(b"\n", b"\r"))
            parts = pending.split(b"\r")
            pending = parts.pop()
            if len(pending) > 65536:
                raise ValueError("SLCANの行末が見つからない")
            for part in parts:
                if not part:
                    continue
                ts = time.time()
                try:
                    text = part.decode("utf-8").strip()
                except UnicodeDecodeError:
                    if not hex_fallback:
                        continue
                    text = part.hex(" ")
                if not text:
                    continue
                try:
                    frame = parse_slcan(text, ts, channel)
                except ValueError:
                    frame = None
                self.state.record(ts, text, frame, channel)

    def stop_logging(self) -> None:
        if self.active:
            self.stop_event.set()
            self.status_var.set("停止処理中")

    def close_serial(self) -> None:
        if self.serial_port is not None:
            try:
                if self.initialized and self.serial_port.is_open:
                    self.serial_port.write(b"C\r")
            except Exception:
                pass
            finally:
                self.serial_port.close()
                self.serial_port = None

    def snapshot(self) -> TelemetrySnapshot:
        if not self.active or self.stop_event.is_set():
            return TelemetrySnapshot()
        if self.mode == "replay":
            if self.paused.is_set():
                return self.paused_snapshot
            return self.state.decoder.snapshot(self.replay_time)
        return self.state.decoder.snapshot()

    def _update_summary(self) -> None:
        s = self.snapshot()
        summary = self.state.summary_only
        speed_value = s.obd_speed_kph if summary else s.speed_kph
        rpm_value = s.obd_rpm if summary else s.rpm
        coolant = s.obd_coolant_c if summary else s.coolant_c
        self.summary_var.set(
            f"{display(speed_value, '.2f')} km/h    {display(rpm_value, '.2f')} rpm     GEAR est {s.gear}"
            f"    水温 {display(coolant, '.0f')} °C    吸気温候補 {display(s.iat_est_c)} °C"
            f"    ブレーキ {display(s.brake)}    駐車候補 {display(s.park_est)}")
        self.detail_var.set(
            f"舵角RAW {display(s.steering_raw)}   駆動RAW {display(s.drive_231_raw, '#04x')}"
            f"   距離推定 {display(s.trip_est_m, '.1f')} m    B6 RAW (201 / 215 / 250)"
            f"   {display(s.b6_201_raw)} / {display(s.b6_215_raw)} / {display(s.b6_250_raw)}")
        self.fuel.update_values(s)
        readings, count = self.state.x1_recent()
        if count and not self.x1_detected:
            self.x1_detected = True
            if self.tabs.select() == str(self.fuel):
                self.tabs.select(self.x1)
            if self.trend_window and self.trend_window.group.get() in ("走行", "OBD"):
                self.trend_window.group.set("X1")
                self.trend_window.switch_group()
        self.x1.update_values(readings, count, s.obd_maf_g_s is not None, not self.active)
        if self.mode:
            simulation = self.mode == "replay" and self.source and self.source.name in (SIMULATION, X1_DEMO)
            source = ("模擬データ・送信なし" if simulation else "CSV再生・送信なし"
                      if self.mode == "replay" else "診断記録" if self.session_obd else "受信のみ")
            if self.obd_details.startswith("OBD停止・"):
                source = self.obd_details.split("　", 1)[-1].splitlines()[0][:27] + "　／　OBD停止・詳細は PID詳細"
            self.obd_note.set(f"0x240 制御候補  {fuel_mode(s.fuel_status_est)}     短期 {display(s.stft_est_pct, '+.2f')} %"
                              f"     長期 {display(s.ltft_est_pct, '+.2f')} %      ｜   {source}"
                              f"     TX {self.state.tx:,}    7E8 応答 {self.state.obd_rx:,}")
            if count:
                self.obd_note.set(f"{source}    ｜    X1  {count:,} 件    TX {self.state.tx:,}    "
                                  f"触媒 B1S1  {display(s.obd_cat1_c, '.1f')} °C    "
                                  f"吸入空気量  {display(s.obd_maf_g_s, '.2f')} g/s")
                if summary:
                    note = (f"次の応答まで {self.next_sample_in:.1f} 秒（記録時刻）"
                            if self.active and self.next_sample_in > .5 else "受信完了時刻で再生")
                    self.detail_var.set(f"X1 復元済み CSV　｜　{note}　｜　5項目のみ表示")
        clock = self.replay_time if self.mode == "replay" else self.state.last_ts
        elapsed = (clock or 0) - (self.state.first_ts or 0)
        speed = f"×{self.speed:g}     " if self.mode == "replay" else ""
        self.clock_var.set(f"{speed}{elapsed:.1f} s   /   {self.state.count:,}")

    def process_queue(self) -> None:
        while not self.events.empty():
            event, text = self.events.get()
            if event == "connected":
                if not self.stop_event.is_set():
                    self.status_var.set(text[0])
                self.obd_details = text[1]
                if text[0].startswith("CAN受信のみ"):
                    self.live_mode.set(PASSIVE)
                    self._set_controls()
                continue
            if event == "end":
                self.close_serial()
                self.live_mode.set(PASSIVE)
                self.active = False
                self.paused.clear()
                self.has_unsaved = self.mode == "live" and bool(self.state.count)
            else:
                self.saving = False
                if event == "raw_saved":
                    self.has_unsaved = False
            if "エラー" in text:
                self.status_var.set(text[:50])
                messagebox.showerror("RX-8 Logger", text)
            else:
                self.status_var.set(text)
            self._set_controls()
        lines = self.state.messages
        batch = [lines.popleft() for _ in range(len(lines))]
        if batch and self.auto_scroll_var.get():
            self.text.configure(state="normal")
            self.text.insert(tk.END, "\n".join(batch[-150:]) + "\n")
            excess = int(self.text.index("end-1c").split(".")[0]) - 2001
            if excess > 0:
                self.text.delete("1.0", f"{excess + 1}.0")
            self.text.see(tk.END)
            self.text.configure(state="disabled")
        self._update_summary()
        self.root.after(80, self.process_queue)

    def clear_display(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", tk.END)
        self.text.configure(state="disabled")

    def save_raw_csv(self) -> None:
        self.save_csv(decoded=False)

    def save_csv(self, decoded: bool, x1: bool = False) -> None:
        if self.active or self.saving:
            messagebox.showinfo("CSV保存", "再生または受信を停止してから保存してね")
            return
        if (x1 and not self.state.x1_rows) or (decoded and not self.state.rows) or (not decoded and self.mode != "live"):
            messagebox.showinfo("CSV保存", "保存対象のデータがありません")
            return
        prefix = "X1" if x1 else "decoded" if decoded else "raw"
        name = filedialog.asksaveasfilename(
            title="CSV保存", defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=datetime.now().strftime(prefix + "_log_%Y%m%d_%H%M%S.csv"))
        if not name:
            return
        path = Path(name)
        if self.source and path.exists() and self.source.exists() and path.samefile(self.source):
            messagebox.showwarning("CSV保存", "再生元とは別の名前を選んでね")
            return
        self.saving = True
        self._set_controls()
        self.status_var.set("保存中")
        threading.Thread(target=self._save, args=(path, decoded, x1), daemon=True).start()

    def _save(self, path: Path, decoded: bool, x1: bool = False) -> None:
        try:
            if x1:
                self.state.save_x1(path)
            elif decoded:
                self.state.save_decoded(path)
            else:
                self.state.save_raw(path)
            self.events.put(("saved" if decoded else "raw_saved", f"保存完了　{path.name}"))
        except Exception as exc:
            self.events.put(("error", f"保存エラー　{exc}"))

    def open_meter_window(self) -> None:
        if self.meter_window:
            self.meter_window.lift()
        else:
            self.meter_window = MeterWindow(self.root, self)

    def open_trend_window(self) -> None:
        if self.trend_window:
            self.trend_window.lift()
        else:
            self.trend_window = TrendWindow(self.root, self)

    def on_close(self) -> None:
        if self.saving:
            self.status_var.set("保存が完了してから終了してね")
            return
        if self.active:
            self.stop_logging()
            self.root.after(100, self.on_close)
            return
        if not self._ready():
            return
        self.state.raw.close()
        self.root.destroy()


BITRATE_MAP = {
    10000: "S0", 20000: "S1", 50000: "S2", 100000: "S3", 125000: "S4",
    250000: "S5", 500000: "S6", 800000: "S7", 1000000: "S8",
}


def main() -> None:
    parser = argparse.ArgumentParser(description="RX-8 PC logger")
    parser.add_argument("--replay", type=Path, help="diCAN, raw CAN or X1 CSV")
    parser.add_argument("--speed", choices=SPEEDS, default="1")
    parser.add_argument("--meter", action="store_true", help="Open the meter on startup")
    args = parser.parse_args()
    root = tk.Tk()
    app = RX8App(root)
    app.speed_var.set(args.speed)
    if args.meter:
        root.after(80, app.open_meter_window)
    if args.replay:
        root.after(50, app.start_replay, args.replay)
    root.mainloop()


if __name__ == "__main__":
    main()
