import csv
import math
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import serial
from serial.tools import list_ports


# ============================================================
# RX-8 6MT constants
# ============================================================
GEAR_RATIOS = {
    1: 3.760,
    2: 2.269,
    3: 1.539,
    4: 1.187,
    5: 1.000,
    6: 0.843,
}
FINAL_RATIO = 4.444
TOTAL_RATIOS = {g: r * FINAL_RATIO for g, r in GEAR_RATIOS.items()}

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
@dataclass
class SlcanFrame:
    can_id: int
    is_extended: bool
    is_remote: bool
    dlc: int
    data: bytes
    raw_text: str


@dataclass
class DecodedSample:
    ts: float
    abs_ts: str
    speed_kph: Optional[float]
    rpm: Optional[float]
    coolant_c: Optional[float]
    oil_temp_c: Optional[float]
    oil_pressure_raw: Optional[float]
    gear: Optional[str]
    fuel_economy: Optional[float]


class GearEstimator:
    def __init__(self) -> None:
        self.calib: Optional[float] = None
        self.last_gear: Optional[int] = None
        self.candidate_gear: Optional[int] = None
        self.candidate_count = 0

    def estimate(self, rpm: Optional[float], speed_kph: Optional[float]) -> str:
        if rpm is None or speed_kph is None:
            self._reset_candidate()
            return "--"

        if rpm < 600 or speed_kph < 8:
            self._reset_candidate()
            return "--"

        measured = rpm / max(speed_kph, 0.1)

        if self.calib is None:
            # 6速巡航に寄せるとズレやすいから、中間の4速を仮基準にするぺこ
            self.calib = measured / TOTAL_RATIOS[4]

        best_gear = min(
            TOTAL_RATIOS.keys(),
            key=lambda g: abs(measured - self.calib * TOTAL_RATIOS[g])
        )

        if best_gear == self.candidate_gear:
            self.candidate_count += 1
        else:
            self.candidate_gear = best_gear
            self.candidate_count = 1

        if self.candidate_count >= 3:
            self.last_gear = best_gear
            # その段が安定したら、その段で少しずつ補正を寄せるぺこ
            target = measured / TOTAL_RATIOS[best_gear]
            self.calib = (self.calib * 0.97) + (target * 0.03)

        return str(self.last_gear) if self.last_gear is not None else "--"

    def _reset_candidate(self) -> None:
        self.candidate_gear = None
        self.candidate_count = 0


class SharedState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.latest = {
            "speed_kph": None,
            "rpm": None,
            "coolant_c": None,
            "oil_temp_c": None,
            "oil_pressure_raw": None,
            "gear": "--",
            "fuel_economy": None,
            "wheel_fl": None,
            "wheel_fr": None,
            "wheel_rl": None,
            "wheel_rr": None,
        }
        self.raw_rows: list[list[str]] = []
        self.decoded_rows: list[DecodedSample] = []
        self.gear_estimator = GearEstimator()
        self.start_monotonic: Optional[float] = None
        self.last_sample_ts = 0.0

    def reset(self) -> None:
        with self.lock:
            self.latest = {
                "speed_kph": None,
                "rpm": None,
                "coolant_c": None,
                "oil_temp_c": None,
                "oil_pressure_raw": None,
                "gear": "--",
                "fuel_economy": None,
                "wheel_fl": None,
                "wheel_fr": None,
                "wheel_rl": None,
                "wheel_rr": None,
            }
            self.raw_rows.clear()
            self.decoded_rows.clear()
            self.gear_estimator = GearEstimator()
            self.start_monotonic = None
            self.last_sample_ts = 0.0

    def add_raw_row(self, abs_ts: str, rel_ts: float, text: str) -> None:
        with self.lock:
            self.raw_rows.append([abs_ts, f"{rel_ts:.3f}", text])

    def apply_frame(self, frame: SlcanFrame) -> None:
        with self.lock:
            cid = frame.can_id
            data = frame.data

            if cid == 0x201 and len(data) >= 8:
                rpm = ((data[0] << 8) | data[1]) / 4.0
                self.latest["rpm"] = rpm

                speed_raw = ((data[4] << 8) | data[5])
                speed_from_201 = (speed_raw - 10000) / 100.0
                if 0 <= speed_from_201 < 350:
                    # 4輪速がまだ来てない時の予備ぺこ
                    if self.latest["speed_kph"] is None:
                        self.latest["speed_kph"] = speed_from_201

            elif cid == 0x4B0 and len(data) >= 8:
                vals = []
                for i in range(0, 8, 2):
                    raw = (data[i] << 8) | data[i + 1]
                    spd = (raw - 10000) / 100.0
                    vals.append(spd if 0 <= spd < 350 else None)
                self.latest["wheel_fl"], self.latest["wheel_fr"], self.latest["wheel_rl"], self.latest["wheel_rr"] = vals
                valid = [v for v in vals if v is not None]
                if valid:
                    # 後輪平均を優先ぺこ。なければ全平均ぺこ
                    rears = [v for v in vals[2:] if v is not None]
                    self.latest["speed_kph"] = sum(rears) / len(rears) if rears else sum(valid) / len(valid)

            elif cid == 0x420 and len(data) >= 5:
                self.latest["coolant_c"] = data[0] - 40
                self.latest["oil_pressure_raw"] = float(data[4])

            elif cid == 0x240 and len(data) >= 4:
                # まだ暫定ぺこ。今の既知仮説を使うぺこ
                self.latest["oil_temp_c"] = data[3] - 40

            elif cid == 0x250 and len(data) >= 4:
                # byte3 は IAT候補だけど、今回は油温表示には使わないぺこ
                pass

            self.latest["gear"] = self.gear_estimator.estimate(self.latest["rpm"], self.latest["speed_kph"])

    def maybe_sample_decoded(self, now_monotonic: float) -> Optional[DecodedSample]:
        with self.lock:
            if self.start_monotonic is None:
                self.start_monotonic = now_monotonic

            rel = now_monotonic - self.start_monotonic
            if rel - self.last_sample_ts < 0.1:
                return None

            self.last_sample_ts = rel
            sample = DecodedSample(
                ts=rel,
                abs_ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                speed_kph=self.latest["speed_kph"],
                rpm=self.latest["rpm"],
                coolant_c=self.latest["coolant_c"],
                oil_temp_c=self.latest["oil_temp_c"],
                oil_pressure_raw=self.latest["oil_pressure_raw"],
                gear=self.latest["gear"],
                fuel_economy=self.latest["fuel_economy"],
            )
            self.decoded_rows.append(sample)
            return sample

    def get_latest_snapshot(self) -> dict:
        with self.lock:
            return dict(self.latest)

    def get_raw_rows(self) -> list[list[str]]:
        with self.lock:
            return list(self.raw_rows)

    def get_decoded_rows(self) -> list[DecodedSample]:
        with self.lock:
            return list(self.decoded_rows)


# ============================================================
# SLCAN parsing
# ============================================================
def parse_slcan_text(text: str) -> Optional[SlcanFrame]:
    if not text:
        return None

    kind = text[0]
    if kind not in ("t", "T", "r", "R"):
        return None

    try:
        if kind in ("t", "r"):
            can_id = int(text[1:4], 16)
            dlc = int(text[4], 16)
            payload = text[5:5 + dlc * 2]
        else:
            can_id = int(text[1:9], 16)
            dlc = int(text[9], 16)
            payload = text[10:10 + dlc * 2]

        data = bytes.fromhex(payload) if kind in ("t", "T") and dlc > 0 else b""
        return SlcanFrame(
            can_id=can_id,
            is_extended=kind in ("T", "R"),
            is_remote=kind in ("r", "R"),
            dlc=dlc,
            data=data,
            raw_text=text,
        )
    except Exception:
        return None


# ============================================================
# Widgets
# ============================================================
class GaugeCanvas(tk.Canvas):
    def __init__(self, master: tk.Misc, title: str, unit: str, min_value: float, max_value: float, warn_value: float | None = None, size: int = 250):
        super().__init__(master, width=size, height=size, highlightthickness=0)
        self.title = title
        self.unit = unit
        self.min_value = min_value
        self.max_value = max_value
        self.warn_value = warn_value
        self.size = size
        self.cx = size / 2
        self.cy = size / 2 + 10
        self.radius = size * 0.36
        self.theme_name = "dark"
        self.needle = None
        self.value_text = None
        self.unit_text = None
        self._render_theme()

    def apply_theme(self, theme_name: str) -> None:
        self.theme_name = theme_name
        self._render_theme()

    def _render_theme(self) -> None:
        c = THEMES[self.theme_name]
        self.configure(bg=c["panel_bg"])
        self.delete("all")
        self.create_text(self.cx, 24, text=self.title, fill=c["text"], font=("Yu Gothic UI", 15, "bold"))

        start_deg = 210
        total = 240
        for i in range(11):
            frac = i / 10.0
            value = self.min_value + (self.max_value - self.min_value) * frac
            angle_deg = start_deg - total * frac
            angle = math.radians(angle_deg)
            outer = self.radius
            inner = self.radius - 18
            x1 = self.cx + inner * math.cos(angle)
            y1 = self.cy - inner * math.sin(angle)
            x2 = self.cx + outer * math.cos(angle)
            y2 = self.cy - outer * math.sin(angle)
            self.create_line(x1, y1, x2, y2, fill=c["text"], width=2)

            tx = self.cx + (self.radius - 36) * math.cos(angle)
            ty = self.cy - (self.radius - 36) * math.sin(angle)
            self.create_text(tx, ty, text=f"{int(value)}", fill=c["muted"], font=("Consolas", 10, "bold"))

        self.create_arc(
            self.cx - self.radius,
            self.cy - self.radius,
            self.cx + self.radius,
            self.cy + self.radius,
            start=-30,
            extent=240,
            style=tk.ARC,
            outline=c["grid"],
            width=4,
        )

        if self.warn_value is not None:
            frac = (self.warn_value - self.min_value) / (self.max_value - self.min_value)
            frac = max(0.0, min(1.0, frac))
            warn_extent = 240 * (1.0 - frac)
            if warn_extent > 0:
                self.create_arc(
                    self.cx - self.radius,
                    self.cy - self.radius,
                    self.cx + self.radius,
                    self.cy + self.radius,
                    start=-30,
                    extent=warn_extent,
                    style=tk.ARC,
                    outline=c["accent4"],
                    width=5,
                )

        self.needle = self.create_line(self.cx, self.cy, self.cx, self.cy - self.radius + 26, fill=c["accent"], width=4)
        self.create_oval(self.cx - 7, self.cy - 7, self.cx + 7, self.cy + 7, fill=c["text"], outline="")
        self.value_text = self.create_text(self.cx, self.cy + 44, text="--", fill=c["text"], font=("Consolas", 22, "bold"))
        self.unit_text = self.create_text(self.cx, self.cy + 76, text=self.unit, fill=c["muted"], font=("Yu Gothic UI", 11, "bold"))

    def set_value(self, value: Optional[float]) -> None:
        if value is None:
            self.itemconfigure(self.value_text, text="--")
            return

        clamped = max(self.min_value, min(self.max_value, value))
        frac = 0.0 if self.max_value == self.min_value else (clamped - self.min_value) / (self.max_value - self.min_value)
        angle_deg = 210 - 240 * frac
        angle = math.radians(angle_deg)
        length = self.radius - 24
        x = self.cx + length * math.cos(angle)
        y = self.cy - length * math.sin(angle)
        self.coords(self.needle, self.cx, self.cy, x, y)
        txt = f"{value:.0f}" if abs(value) >= 100 else f"{value:.1f}"
        self.itemconfigure(self.value_text, text=txt)


class ValueTile(ttk.Frame):
    def __init__(self, master: tk.Misc, title: str, value_var: tk.StringVar, note_var: tk.StringVar | None = None) -> None:
        super().__init__(master, padding=10)
        ttk.Label(self, text=title, font=("Yu Gothic UI", 11, "bold")).pack(anchor="center")
        ttk.Label(self, textvariable=value_var, font=("Consolas", 20, "bold")).pack(anchor="center", pady=(8, 0))
        if note_var is not None:
            ttk.Label(self, textvariable=note_var).pack(anchor="center", pady=(6, 0))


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
        snap = self.app.state.get_latest_snapshot()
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
        w = max(self.winfo_width(), 900)
        h = max(self.winfo_height(), 640)

        self.create_rectangle(0, 0, w, h, fill=bg, outline="")
        self._draw_top_bar(w, bg, line_dim, cyan2, blue, magenta, red)

        cx = w * 0.50
        cy = h * 0.47
        radius = min(w * 0.25, h * 0.34)
        rpm = snap.get("rpm")
        speed = snap.get("speed_kph")
        gear = snap.get("gear") or "--"
        coolant = snap.get("coolant_c")
        oil_temp = snap.get("oil_temp_c")
        oil_pressure = snap.get("oil_pressure_raw")
        fuel = snap.get("fuel_economy")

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

        speed_text = "--" if speed is None else f"{int(round(speed))}"
        self.create_text(cx, cy - 6, text=speed_text, fill=text_main,
                         font=("Segoe UI", int(radius * 0.72), "bold"))
        self.create_text(cx, cy + radius * 0.20, text="km/h", fill=text_muted,
                         font=("Segoe UI", int(radius * 0.12), "bold"))
        self.create_text(cx, cy - radius * 0.40, text="RPM ×1000", fill=text_muted,
                         font=("Segoe UI", int(radius * 0.10), "bold"))

        self._neon_box(cx - radius * 0.36, cy + radius * 0.34,
                       cx + radius * 0.36, cy + radius * 0.68,
                       outline=cyan, fill=panel_bg, chamfer=18, width=2)
        self.create_text(cx - radius * 0.05, cy + radius * 0.51,
                         text=str(gear), fill=text_main,
                         font=("Segoe UI", int(radius * 0.40), "bold"))
        self.create_text(cx + radius * 0.18, cy + radius * 0.50,
                         text="GEAR", fill=text_muted,
                         font=("Segoe UI", int(radius * 0.08), "bold"), anchor="w")

        left_x0 = w * 0.06
        left_x1 = w * 0.26
        right_x0 = w * 0.74
        right_x1 = w * 0.94
        card_h = h * 0.17

        self._draw_card(left_x0, h * 0.21, left_x1, h * 0.21 + card_h,
                        "WATER", "--" if coolant is None else f"{int(round(coolant))}", "°C",
                        cyan, panel_bg, text_main, text_muted, "RX-8 COOLANT")
        self._draw_card(left_x0, h * 0.43, left_x1, h * 0.43 + card_h,
                        "OIL TEMP", "--" if oil_temp is None else f"{int(round(oil_temp))}", "°C",
                        cyan, panel_bg, text_main, text_muted, "暫定デコード")
        self._draw_card(right_x0, h * 0.35, right_x1, h * 0.35 + card_h,
                        "FUEL ECON", "--" if fuel is None else f"{fuel:.1f}", "",
                        cyan, panel_bg, text_main, text_muted, "未確定")
        oil_raw_text = "--" if oil_pressure is None else f"{int(round(oil_pressure))}"
        self._draw_card(right_x0, h * 0.57, right_x1, h * 0.57 + card_h,
                        "OIL PRESS", oil_raw_text, "",
                        cyan, panel_bg, text_main, text_muted, "raw / 暫定")

        status_y0 = h * 0.90
        self._neon_box(w * 0.04, status_y0, w * 0.96, h * 0.975,
                       outline=cyan, fill=panel_bg, chamfer=18, width=2)
        rec_on = bool(self.app.serial_port and self.app.serial_port.is_open)
        self.create_text(w * 0.12, h * 0.938, text="REC", fill=text_main,
                         font=("Segoe UI", int(h * 0.032), "bold"))
        self.create_oval(w * 0.18, h * 0.923, w * 0.20, h * 0.953,
                         fill=red if rec_on else line_dim, outline="")
        self.create_line(w * 0.33, status_y0 + 8, w * 0.33, h * 0.975 - 8, fill=line_dim, width=2)
        self.create_line(w * 0.67, status_y0 + 8, w * 0.67, h * 0.975 - 8, fill=line_dim, width=2)
        self.create_text(w * 0.50, h * 0.938,
                         text="CAN OK" if rec_on else "CAN STOP",
                         fill=green if rec_on else text_muted,
                         font=("Consolas", int(h * 0.033), "bold"))
        last_ts = datetime.now().strftime("%H:%M:%S")
        self.create_text(w * 0.82, h * 0.938,
                         text=f"LOG {last_ts}",
                         fill=text_main,
                         font=("Consolas", int(h * 0.030), "bold"))

    def _draw_top_bar(self, w: int, bg: str, line_dim: str, cyan2: str, blue: str, magenta: str, red: str) -> None:
        y0, y1 = 18, 56
        self._neon_box(18, y0, w - 18, y1, outline=line_dim, fill=bg, chamfer=18, width=1)
        colors = [cyan2] * 5 + [blue] * 3 + [magenta] * 3 + [red] * 2
        gap = 12
        bar_w = (w - 110 - gap * (len(colors) - 1)) / len(colors)
        x = 36
        for color in colors:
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
            tx = cx + (radius - 62) * math.cos(angle)
            ty = cy - (radius - 62) * math.sin(angle)
            color = red if val >= 8 else text_main
            self.create_text(tx, ty, text=str(val), fill=color,
                             font=("Segoe UI", int(radius * 0.13), "bold"))

    def _draw_rpm_needle(self, cx: float, cy: float, radius: float,
                         rpm: Optional[float], blue: str, cyan2: str) -> None:
        if rpm is None:
            rpm = 0.0
        rpm = max(0.0, min(11000.0, rpm))
        frac = rpm / 11000.0
        start_deg = 225
        end_deg = -45
        angle_deg = start_deg - (start_deg - end_deg) * frac
        angle = math.radians(angle_deg)
        length = radius - 10
        tail = radius * 0.22
        x1 = cx - tail * math.cos(angle)
        y1 = cy + tail * math.sin(angle)
        x2 = cx + length * math.cos(angle)
        y2 = cy - length * math.sin(angle)
        self.create_line(x1, y1, x2, y2, fill=cyan2, width=6)
        self.create_line(cx, cy, x2, y2, fill=blue, width=3)
        self.create_oval(cx - 11, cy - 11, cx + 11, cy + 11, fill=blue, outline="")
        self.create_oval(cx - 6, cy - 6, cx + 6, cy + 6, fill=cyan2, outline="")

    def _draw_card(self, x0: float, y0: float, x1: float, y1: float,
                   title: str, value: str, unit: str, outline: str,
                   fill: str, text_main: str, text_muted: str, note: str) -> None:
        self._neon_box(x0, y0, x1, y1, outline=outline, fill=fill, chamfer=18, width=2)
        self.create_text((x0 + x1) / 2, y0 + 26, text=title, fill=outline,
                         font=("Segoe UI", 16, "bold"))
        self.create_text((x0 + x1) / 2 - (10 if unit else 0), (y0 + y1) / 2 + 8,
                         text=value, fill=text_main, font=("Segoe UI", 38, "bold"))
        if unit:
            self.create_text((x0 + x1) / 2 + 54, (y0 + y1) / 2 + 20,
                             text=unit, fill=text_main, font=("Segoe UI", 18, "bold"))
        self.create_line(x0 + 30, y1 - 42, x1 - 30, y1 - 42, fill="#1b4663" if self.theme_name == "dark" else "#d7e6f4")
        self.create_text((x0 + x1) / 2, y1 - 16, text=note, fill=text_muted,
                         font=("Segoe UI", 12, "bold"))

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
        self.geometry("1480x900")
        self.minsize(1120, 720)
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
        self.geometry("1380x860")
        self.minsize(1100, 720)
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

        grid = ttk.Frame(top)
        grid.pack(fill=tk.BOTH, expand=True)
        for r in range(3):
            grid.rowconfigure(r, weight=1)
        for c in range(2):
            grid.columnconfigure(c, weight=1)

        self.speed_canvas = self._make_panel(grid, 0, 0, "速度", "km/h", "speed_kph")
        self.rpm_canvas = self._make_panel(grid, 0, 1, "回転数", "rpm", "rpm")
        self.coolant_canvas = self._make_panel(grid, 1, 0, "水温", "°C", "coolant_c")
        self.oil_temp_canvas = self._make_panel(grid, 1, 1, "油温(暫定)", "°C", "oil_temp_c")
        self.gear_canvas = self._make_panel(grid, 2, 0, "ギア推定", "gear", "gear")
        self.fuel_canvas = self._make_panel(grid, 2, 1, "燃費(未確定)", "-", "fuel_economy")

        self.apply_theme(self.theme_var.get())
        self.after(200, self.refresh)

    def _make_panel(self, parent: tk.Widget, row: int, col: int, title: str, unit: str, key: str) -> tk.Canvas:
        frame = ttk.LabelFrame(parent, text=f"{title} [{unit}]", padding=6)
        frame.grid(row=row, column=col, sticky="nsew", padx=8, pady=8)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        canvas = tk.Canvas(frame, highlightthickness=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        color_key = {
            "speed_kph": "accent",
            "rpm": "accent2",
            "coolant_c": "accent3",
            "oil_temp_c": "accent4",
            "gear": "accent5",
            "fuel_economy": "accent6",
        }[key]
        self._canvas_map.append((canvas, key, title, color_key))
        return canvas

    def apply_theme_from_control(self) -> None:
        self.app.theme_var.set(self.theme_var.get())
        self.app.apply_theme_all()

    def apply_theme(self, theme_name: str) -> None:
        c = THEMES[theme_name]
        self.configure(bg=c["window_bg"])
        for canvas, _, _, _ in self._canvas_map:
            canvas.configure(bg=c["panel_bg"])

    def save_decoded_csv(self) -> None:
        rows = self.app.state.get_decoded_rows()
        if not rows:
            messagebox.showinfo("情報", "保存する波形データがまだないぺこ")
            return

        default_name = datetime.now().strftime("decoded_log_%Y%m%d_%H%M%S.csv")
        file_path = filedialog.asksaveasfilename(
            title="波形データCSV保存",
            defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV", "*.csv")],
        )
        if not file_path:
            return

        path = Path(file_path)
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["absolute_time", "relative_seconds", "speed_kph", "rpm", "coolant_c", "oil_temp_c", "oil_pressure_raw", "gear", "fuel_economy"])
            for r in rows:
                writer.writerow([r.abs_ts, f"{r.ts:.3f}", r.speed_kph, r.rpm, r.coolant_c, r.oil_temp_c, r.oil_pressure_raw, r.gear, r.fuel_economy])
        messagebox.showinfo("保存完了", f"保存したぺこ\n{path}")

    def refresh(self) -> None:
        if not self.winfo_exists():
            return

        self.theme_var.set(self.app.theme_var.get())
        self.apply_theme(self.theme_var.get())

        rows = self.app.state.get_decoded_rows()
        span_sec = SPAN_OPTIONS[self.span_var.get()]
        now_ts = rows[-1].ts if rows else 0.0
        visible = [r for r in rows if now_ts - r.ts <= span_sec]

        for canvas, key, title, color_key in self._canvas_map:
            self._draw_series(canvas, visible, key, title, THEMES[self.theme_var.get()][color_key])

        self.after(250, self.refresh)

    def _draw_series(self, canvas: tk.Canvas, rows: list[DecodedSample], key: str, title: str, line_color: str) -> None:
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
            values = []
            for r in rows:
                try:
                    values.append(float(r.gear) if r.gear not in (None, "--", "N") else None)
                except Exception:
                    values.append(None)
        else:
            values = [getattr(r, key) for r in rows]

        valid_pairs = [(r.ts, v) for r, v in zip(rows, values) if v is not None]
        if not valid_pairs:
            canvas.create_text(w / 2, h / 2, text=f"{title}: 未確定", fill=c["muted"], font=("Yu Gothic UI", 12, "bold"))
            return

        # 描画点を間引くぺこ
        step = max(1, len(valid_pairs) // max(120, plot_w // 3))
        valid_pairs = valid_pairs[::step]

        ts0 = rows[0].ts
        ts1 = rows[-1].ts
        span = max(1e-6, ts1 - ts0)
        vals = [v for _, v in valid_pairs]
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

        points = []
        for ts, val in valid_pairs:
            points.extend([x_map(ts), y_map(val)])

        if len(points) >= 4:
            canvas.create_line(*points, fill=line_color, width=2, smooth=False)

        # ラベル
        canvas.create_text(left + 4, top + 4, anchor="nw", text=f"max {max(vals):.1f}", fill=c["muted"], font=("Consolas", 10))
        canvas.create_text(left + 4, bottom - 2, anchor="sw", text=f"min {min(vals):.1f}", fill=c["muted"], font=("Consolas", 10))
        canvas.create_text(right - 4, bottom + 2, anchor="se", text=f"{int(span)} s", fill=c["muted"], font=("Consolas", 10))
        canvas.create_text(right - 4, top + 4, anchor="ne", text=f"last {vals[-1]:.1f}", fill=c["text"], font=("Consolas", 10, "bold"))

    def _on_close(self) -> None:
        self.app.trend_window = None
        self.destroy()


# ============================================================
# Main app
# ============================================================
class RX8App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("RX-8 Logger / Meter / Trend")
        self.root.geometry("1240x820")
        self.root.minsize(1060, 720)
        self.root.bind_all("<space>", self.on_space_key)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.state = SharedState()
        self.msg_queue: queue.Queue[str] = queue.Queue()
        self.stop_event = threading.Event()
        self.reader_thread: Optional[threading.Thread] = None
        self.serial_port: Optional[serial.Serial] = None
        self.serial_buffer = bytearray()

        self.port_var = tk.StringVar()
        self.baud_var = tk.StringVar(value="115200")
        self.can_bitrate_var = tk.StringVar(value="500000")
        self.status_var = tk.StringVar(value="停止中")
        self.auto_scroll_var = tk.BooleanVar(value=True)
        self.hex_fallback_var = tk.BooleanVar(value=False)
        self.slcan_init_var = tk.BooleanVar(value=True)
        self.slcan_listen_only_var = tk.BooleanVar(value=True)
        self.theme_var = tk.StringVar(value="dark")

        self.meter_window: Optional[MeterWindow] = None
        self.trend_window: Optional[TrendWindow] = None

        self._build_ui()
        self.refresh_ports()
        self.process_queue()
        self.sample_loop()
        self.apply_theme_all()

    # ---------------- UI ----------------
    def _build_ui(self) -> None:
        style = ttk.Style()
        style.configure("BigAction.TButton", font=("Yu Gothic UI", 14, "bold"), padding=(22, 14))

        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)

        top = ttk.Frame(outer)
        top.pack(fill=tk.X)

        # Port row
        port_row = ttk.LabelFrame(top, text="接続", padding=10)
        port_row.pack(fill=tk.X)

        ttk.Label(port_row, text="USBシリアル").grid(row=0, column=0, sticky="w")
        self.port_combo = ttk.Combobox(port_row, textvariable=self.port_var, width=42, state="readonly")
        self.port_combo.grid(row=0, column=1, sticky="ew", padx=(6, 8))
        ttk.Button(port_row, text="更新", command=self.refresh_ports).grid(row=0, column=2, padx=(0, 8))

        ttk.Label(port_row, text="Serial Baud").grid(row=0, column=3, sticky="w")
        ttk.Combobox(port_row, textvariable=self.baud_var, width=10, state="readonly", values=["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"]).grid(row=0, column=4, padx=(6, 8))

        ttk.Label(port_row, text="CAN bitrate").grid(row=0, column=5, sticky="w")
        ttk.Combobox(port_row, textvariable=self.can_bitrate_var, width=10, state="readonly", values=["10000", "20000", "50000", "100000", "125000", "250000", "500000", "800000", "1000000"]).grid(row=0, column=6, padx=(6, 8))

        ttk.Checkbutton(port_row, text="SLCAN初期化", variable=self.slcan_init_var).grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Checkbutton(port_row, text="Listen Only", variable=self.slcan_listen_only_var).grid(row=1, column=1, sticky="w", pady=(8, 0))
        ttk.Checkbutton(port_row, text="非UTFはHEX表示", variable=self.hex_fallback_var).grid(row=1, column=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(port_row, text="自動スクロール", variable=self.auto_scroll_var).grid(row=1, column=3, sticky="w", pady=(8, 0))

        ttk.Label(port_row, text="テーマ").grid(row=1, column=5, sticky="e", pady=(8, 0))
        ttk.Combobox(port_row, textvariable=self.theme_var, width=8, state="readonly", values=["dark", "light"]).grid(row=1, column=6, sticky="w", pady=(8, 0))
        ttk.Button(port_row, text="テーマ反映", command=self.apply_theme_all).grid(row=1, column=7, padx=(8, 0), pady=(8, 0))

        port_row.columnconfigure(1, weight=1)

        # Action row
        action_row = ttk.Frame(top, padding=(0, 10, 0, 0))
        action_row.pack(fill=tk.X)
        self.start_button = ttk.Button(action_row, text="ログ開始 [Space]", style="BigAction.TButton", command=self.start_logging)
        self.start_button.pack(side=tk.LEFT, padx=(0, 8))
        self.stop_button = ttk.Button(action_row, text="ログ停止 [Space]", style="BigAction.TButton", command=self.stop_logging, state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, padx=(0, 16))
        ttk.Button(action_row, text="表示クリア", command=self.clear_display).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(action_row, text="生データCSV保存", command=self.save_raw_csv).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Button(action_row, text="2: メーター表示", command=self.open_meter_window).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(action_row, text="3: 波形表示", command=self.open_trend_window).pack(side=tk.LEFT)

        ttk.Label(action_row, textvariable=self.status_var, font=("Yu Gothic UI", 11, "bold")).pack(side=tk.RIGHT)

        # Log viewer
        viewer = ttk.LabelFrame(outer, text="1: 生データロガー", padding=8)
        viewer.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        viewer.rowconfigure(0, weight=1)
        viewer.columnconfigure(0, weight=1)

        self.text = tk.Text(viewer, wrap="none", font=("Consolas", 10), undo=False)
        self.text.grid(row=0, column=0, sticky="nsew")
        ybar = ttk.Scrollbar(viewer, orient="vertical", command=self.text.yview)
        ybar.grid(row=0, column=1, sticky="ns")
        xbar = ttk.Scrollbar(viewer, orient="horizontal", command=self.text.xview)
        xbar.grid(row=1, column=0, sticky="ew")
        self.text.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)

    # ---------------- Theme ----------------
    def apply_theme_all(self) -> None:
        theme_name = self.theme_var.get()
        c = THEMES[theme_name]
        self.root.configure(bg=c["window_bg"])
        self.text.configure(
            bg=c["panel_bg"],
            fg=c["text"],
            insertbackground=c["text"],
            selectbackground=c["accent"],
            selectforeground=c["panel_bg"],
        )
        if self.meter_window and self.meter_window.winfo_exists():
            self.meter_window.apply_theme(theme_name)
        if self.trend_window and self.trend_window.winfo_exists():
            self.trend_window.apply_theme(theme_name)

    # ---------------- Port ----------------
    def refresh_ports(self) -> None:
        ports = []
        selected_value = self.port_var.get().split(" ")[0] if self.port_var.get() else ""
        for p in list_ports.comports():
            label = f"{p.device}  {p.description}"
            ports.append(label)
        self.port_combo["values"] = ports

        preferred = None
        for item in ports:
            if item.startswith("COM7 ") or item == "COM7":
                preferred = item
                break
        if preferred:
            self.port_var.set(preferred)
        elif selected_value:
            for item in ports:
                if item.startswith(selected_value):
                    self.port_var.set(item)
                    break
        elif ports:
            self.port_var.set(ports[0])
        else:
            self.port_var.set("")

    def get_selected_port_name(self) -> str:
        return self.port_var.get().split(" ")[0].strip()

    # ---------------- Logging ----------------
    def on_space_key(self, event=None) -> None:
        widget = self.root.focus_get()
        cls = widget.__class__.__name__ if widget is not None else ""
        if cls in {"Entry", "TEntry", "Combobox", "TCombobox"}:
            return
        if self.start_button["state"] != tk.DISABLED:
            self.start_logging()
        else:
            self.stop_logging()

    def log_status(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.msg_queue.put(f"[{stamp}] {message}")

    def start_logging(self) -> None:
        if self.serial_port and self.serial_port.is_open:
            return

        port_name = self.get_selected_port_name()
        if not port_name:
            messagebox.showwarning("警告", "COMポートを選べぺこ")
            return

        try:
            baud = int(self.baud_var.get())
        except ValueError:
            messagebox.showerror("エラー", "Baudが変ぺこ")
            return

        try:
            self.serial_port = serial.Serial(port=port_name, baudrate=baud, timeout=0.05, write_timeout=1.0)
            self.serial_buffer = bytearray()
            self.state.reset()

            if self.slcan_init_var.get():
                self.init_slcan()

            self.stop_event.clear()
            self.reader_thread = threading.Thread(target=self.read_loop, daemon=True)
            self.reader_thread.start()

            self.start_button.config(state=tk.DISABLED)
            self.stop_button.config(state=tk.NORMAL)
            self.status_var.set(f"ログ中: {port_name} @ {baud}")
            self.log_status(f"ログ開始 {port_name} @ {baud}")
        except Exception as exc:
            messagebox.showerror("開始エラー", f"開始できなかったぺこ\n{exc}")
            self.close_serial()

    def stop_logging(self) -> None:
        self.stop_event.set()
        if self.reader_thread and self.reader_thread.is_alive():
            self.reader_thread.join(timeout=1.0)

        if self.serial_port and self.serial_port.is_open and self.slcan_init_var.get():
            try:
                self.serial_port.write(b"C\r")
                self.serial_port.flush()
            except Exception:
                pass

        self.close_serial()
        self.start_button.config(state=tk.NORMAL)
        self.stop_button.config(state=tk.DISABLED)
        self.status_var.set("停止中")
        self.log_status("ログ停止")

    def close_serial(self) -> None:
        if self.serial_port:
            try:
                if self.serial_port.is_open:
                    self.serial_port.close()
            except Exception:
                pass
        self.serial_port = None

    def init_slcan(self) -> None:
        if not self.serial_port:
            return
        bitrate_map = {
            10000: "S0", 20000: "S1", 50000: "S2", 100000: "S3", 125000: "S4",
            250000: "S5", 500000: "S6", 800000: "S7", 1000000: "S8",
        }
        can_bitrate = int(self.can_bitrate_var.get())
        if can_bitrate not in bitrate_map:
            raise ValueError("SLCANの標準bitrateじゃないぺこ")

        self.serial_port.reset_input_buffer()
        self.serial_port.reset_output_buffer()

        commands = ["C\r", bitrate_map[can_bitrate] + "\r"]
        commands.append("L\r" if self.slcan_listen_only_var.get() else "O\r")
        for cmd in commands:
            self.serial_port.write(cmd.encode("ascii"))
            self.serial_port.flush()
            time.sleep(0.05)
        self.log_status(f"SLCAN初期化: CAN {can_bitrate} bps / {'listen-only' if self.slcan_listen_only_var.get() else 'normal'}")

    def read_loop(self) -> None:
        start_mono = time.monotonic()
        while not self.stop_event.is_set():
            try:
                if not self.serial_port:
                    break
                raw = self.serial_port.read(4096)
                if not raw:
                    continue

                self.serial_buffer.extend(raw)
                parts = []
                while True:
                    cut_positions = [p for p in (self.serial_buffer.find(b"\r"), self.serial_buffer.find(b"\n")) if p != -1]
                    if not cut_positions:
                        break
                    cut = min(cut_positions)
                    part = bytes(self.serial_buffer[:cut])
                    del self.serial_buffer[:cut + 1]
                    if part:
                        parts.append(part)

                rel_ts = time.monotonic() - start_mono
                abs_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

                for part in parts:
                    try:
                        text = part.decode("utf-8", errors="strict").strip()
                    except UnicodeDecodeError:
                        if self.hex_fallback_var.get():
                            text = part.hex(" ")
                        else:
                            continue
                    if not text:
                        continue
                    self.state.add_raw_row(abs_ts, rel_ts, text)
                    self.msg_queue.put(f"{rel_ts:10.3f}s | {text}")

                    frame = parse_slcan_text(text)
                    if frame:
                        self.state.apply_frame(frame)
            except Exception as exc:
                self.msg_queue.put(f"[ERROR] {exc}")
                self.stop_event.set()
                break

        self.root.after(0, self._stopped_from_thread)

    def _stopped_from_thread(self) -> None:
        if self.start_button["state"] == tk.DISABLED:
            self.close_serial()
            self.start_button.config(state=tk.NORMAL)
            self.stop_button.config(state=tk.DISABLED)
            self.status_var.set("停止中")

    # ---------------- Display ----------------
    def append_text(self, line: str) -> None:
        self.text.insert(tk.END, line + "\n")
        if self.auto_scroll_var.get():
            self.text.see(tk.END)

    def process_queue(self) -> None:
        try:
            while True:
                line = self.msg_queue.get_nowait()
                self.append_text(line)
        except queue.Empty:
            pass
        self.root.after(80, self.process_queue)

    def sample_loop(self) -> None:
        if self.start_button["state"] == tk.DISABLED:
            self.state.maybe_sample_decoded(time.monotonic())
        self.root.after(100, self.sample_loop)

    def clear_display(self) -> None:
        self.text.delete("1.0", tk.END)
        self.state.reset()
        self.log_status("表示とログバッファをクリア")

    # ---------------- Save ----------------
    def save_raw_csv(self) -> None:
        rows = self.state.get_raw_rows()
        if not rows:
            messagebox.showinfo("情報", "保存する生ログがまだないぺこ")
            return
        default_name = datetime.now().strftime("raw_log_%Y%m%d_%H%M%S.csv")
        file_path = filedialog.asksaveasfilename(title="生データCSV保存", defaultextension=".csv", initialfile=default_name, filetypes=[("CSV", "*.csv")])
        if not file_path:
            return
        path = Path(file_path)
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["absolute_time", "relative_seconds", "data"])
            writer.writerows(rows)
        messagebox.showinfo("保存完了", f"保存したぺこ\n{path}")

    # ---------------- Child windows ----------------
    def open_meter_window(self) -> None:
        if self.meter_window and self.meter_window.winfo_exists():
            self.meter_window.lift()
            self.meter_window.focus_force()
            return
        self.meter_window = MeterWindow(self.root, self)

    def open_trend_window(self) -> None:
        if self.trend_window and self.trend_window.winfo_exists():
            self.trend_window.lift()
            self.trend_window.focus_force()
            return
        self.trend_window = TrendWindow(self.root, self)

    # ---------------- Close ----------------
    def on_close(self) -> None:
        self.stop_logging()
        if self.meter_window and self.meter_window.winfo_exists():
            self.meter_window.destroy()
        if self.trend_window and self.trend_window.winfo_exists():
            self.trend_window.destroy()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    app = RX8App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
