"""Fuel/OBD view shared by live sessions and playback."""
from __future__ import annotations

from tkinter import ttk
import tkinter as tk

from .obd import OBD_TTL


def fuel_mode(code):
    if code is None:
        return "—"
    return {1: "OL  01", 2: "CL  02", 4: "OL  04", 8: "08", 16: "10"}.get(int(code), f"{int(code):02X}")


def value_of(v, fmt):
    if v is None:
        return "—"
    return fuel_mode(v) if fmt == "fuel" else format(v, fmt)


# label, data key, presentation, unit, identifier
COLUMNS = (
    ("触媒・空燃比", (
        ("触媒温度  B1S1", "obd_cat1_c", ".1f", "°C", "3C"),
        ("触媒温度  B1S2", "obd_cat2_c", ".1f", "°C", "3E"),
        ("空燃比  AFR", "obd_afr", ".2f", "", "λ×14.7"),
        ("前側  λ", "obd_lambda", ".4f", "", "34/24"),
        ("目標  λ", "obd_target_lambda", ".4f", "", "44"))),
    ("O₂ センサー・診断値", (
        ("前側電流", "obd_o2_front_ma", "+.3f", "mA", "34"),
        ("前側電圧", "obd_o2_front_v", ".3f", "V", "24/14"),
        ("後側電圧", "obd_o2_rear_v", ".3f", "V", "15"),
        ("燃料制御", "obd_fuel_status", "fuel", "", "03"),
        ("エンジン負荷", "obd_load_pct", ".1f", "%", "04"))),
    ("燃料補正の照合", (
        ("短期  STFT", "stft_est_pct", "+.2f", "%", "B4 推定"),
        ("短期  STFT", "obd_stft_pct", "+.2f", "%", "06"),
        ("長期  LTFT", "ltft_est_pct", "+.2f", "%", "B5 推定"),
        ("長期  LTFT", "obd_ltft_pct", "+.2f", "%", "07"),
        ("エンジン負荷", "load_est_pct", ".1f", "%", "B2 推定"))),
)


class FuelPanel(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent, padding=(6, 6))
        self.cells = []
        self.headers = []
        self.frames = []
        self.rowconfigure(0, weight=1)
        for x, (section, items) in enumerate(COLUMNS):
            self.columnconfigure(x, weight=1, uniform="cols")
            col = tk.Frame(self, padx=10, pady=3)
            col.grid(row=0, column=x, padx=4, sticky="nsew")
            self.frames.append(col)
            col.columnconfigure(0, weight=1)
            hdr = tk.Label(col, text=section, font=("Yu Gothic UI", -15, "bold"), anchor="w")
            hdr.grid(column=0, row=0, columnspan=3, sticky="ew", pady=(1, 3))
            self.headers.append(hdr)
            for i, (label, key, fmt, unit, pid) in enumerate(items, 1):
                col.rowconfigure(i, weight=1, uniform="metrics")
                name = tk.Label(col, text=label, font=("Yu Gothic UI", -14), anchor="w")
                name.grid(column=0, row=i, sticky="ew")
                source = tk.Label(col, text=pid, font=("Yu Gothic UI", -12), anchor="e")
                source.grid(column=1, row=i, padx=(2, 6))
                value = tk.Label(col, text="—", anchor="e", font=("Consolas", -17, "bold"), width=11)
                value.grid(column=2, row=i, sticky="e")
                self.cells.append((name, source, value, key, fmt, unit))
        self.note = ttk.Label(self, text=f"PID は16進数　｜　B2・B4・B5 は 0x240 の候補値　｜　OBD は受信から {OBD_TTL:g} 秒で失効　｜　—  未取得",
                              font=("Yu Gothic UI", -13), anchor="w")
        self.note.grid(row=1, column=0, columnspan=3, sticky="ew", padx=4, pady=(5, 0))

    def theme(self, colors):
        self.c = colors
        bg = colors["panel_bg"]
        for box in self.frames:
            box.configure(bg=bg)
        for idx, label in enumerate(self.headers):
            label.configure(bg=bg, fg=colors[("accent", "accent2", "accent3")[idx]])
        for name, source, value, key, fmt, unit in self.cells:
            name.configure(bg=bg, fg=colors["text"])
            source.configure(bg=bg, fg=colors["muted"])
            value.configure(bg=bg, fg=colors["text"])

    def update_values(self, snap):
        for name, source, value, key, fmt, unit in self.cells:
            current = getattr(snap, key)
            text = value_of(current, fmt)
            if unit and current is not None:
                text += " " + unit
            ink = self.c["muted"] if current is None else (
                self.c["accent3"] if not key.startswith("obd_") else self.c["text"])
            value.configure(text=text, fg=ink)
