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


class X1Panel(ttk.Frame):
    """One completed response per point. The chart never bridges missing replies."""
    METRICS = (
        ("触媒温度  B1S1", "3C", "obd_cat1_c", ".1f", "°C"),
        ("吸入空気量", "10", "obd_maf_g_s", ".2f", "g/s"),
        ("冷却水温", "05", "obd_coolant_c", ".0f", "°C"),
        ("エンジン回転数", "0C", "obd_rpm", ".2f", "rpm"),
        ("車速", "0D", "obd_speed_kph", ".0f", "km/h"),
    )

    def __init__(self, parent, save):
        super().__init__(parent, padding=6)
        self.status = ttk.Label(self, anchor="w", font=("Yu Gothic UI", -14, "bold"))
        self.status.grid(row=0, column=0, columnspan=4, sticky="ew", padx=5)
        self.save = ttk.Button(self, text="X1 CSV保存", command=save, state="disabled")
        self.save.grid(row=0, column=4, sticky="e", padx=4)
        self.cards = []
        for index, (label, pid, key, fmt, unit) in enumerate(self.METRICS):
            self.columnconfigure(index, weight=1, uniform="x1")
            box = tk.Frame(self, padx=8, pady=4)
            box.grid(row=1, column=index, sticky="nsew", padx=4, pady=5)
            name = tk.Label(box, text=f"{label}   ·   {pid}", font=("Yu Gothic UI", -14), anchor="w")
            name.pack(fill="x")
            suffix = tk.Label(box, text=unit, font=("Consolas", -14))
            suffix.pack(side="right", anchor="s", pady=3)
            value = tk.Label(box, text="—", anchor="w", font=("Consolas", -26, "bold"))
            value.pack(fill="x", expand=True)
            self.cards.append((box, name, value, suffix))
        self.rowconfigure(2, weight=1)
        self.plot = tk.Canvas(self, width=1, height=60, highlightthickness=0)
        self.plot.grid(row=2, column=0, columnspan=5, sticky="nsew", padx=4)
        self._drawn = None

    def theme(self, colors):
        self.c = colors
        for i, (box, name, value, suffix) in enumerate(self.cards):
            for widget in (box, name, value, suffix):
                widget.configure(bg=colors["panel_bg"])
            name.configure(fg=colors["text"])
            suffix.configure(fg=colors["muted"])
            value.configure(fg=colors["accent3" if i == 0 else "accent"])
        self.plot.configure(bg=colors["panel_bg"])
        self._drawn = None

    def update_values(self, readings, count, current, stopped):
        last = readings[-1] if readings else None
        if last is None:
            text = "X1 の5項目応答を待機中　｜　実車では X1 を接続して「CAN受信のみ」を選択"
        else:
            state = "最終受信値" if stopped else "受信中" if current else "応答待ち・現在値なし"
            text = f"X1 形式   {count:,} 件　｜　{state}　｜　触媒温度は ECU の推定値の場合あり"
        self.status.configure(text=text)
        for (_, _, value, _), (_, _, key, fmt, _) in zip(self.cards, self.METRICS):
            v = getattr(last, key) if last and (stopped or current) else None
            value.configure(text=value_of(v, fmt))
        w, h = self.plot.winfo_width(), self.plot.winfo_height()
        if (count, w, h, last) == self._drawn or w < 100 or h < 40:
            return
        self._drawn = (count, w, h, last)
        p, c = self.plot, self.c
        p.delete("all")
        if not readings:
            p.create_text(w/2, h/2, text="「X1模擬」で受信から表示までを試せます", fill=c["muted"],
                          font=("Yu Gothic UI", -15))
            return
        end = last.timestamp
        begin = end - 60
        rows = [s for s in readings if s.timestamp >= begin]
        low = min(s.obd_cat1_c for s in rows)
        high = max(s.obd_cat1_c for s in rows)
        p.create_text(12, 12, anchor="w", text=f"触媒温度  B1S1    /    直近60秒     {low:.1f} ～ {high:.1f} °C",
                      fill=c["text"], font=("Yu Gothic UI", -13, "bold"))
        top, bottom = 26, max(27, h-20)
        for n in range(5):
            x = 18 + (w-36)*n/4
            p.create_line(x, top, x, bottom, fill=c["grid"])
            p.create_text(x, h-9, text=f"{(n-4)*15}s", fill=c["muted"], font=("Consolas", -11))
        prev = None
        for s in rows:
            x = 18 + (w-36)*(s.timestamp-begin)/60
            y = (bottom - (bottom-top)*(s.obd_cat1_c-low)/(high-low) if high > low
                 else (bottom+top)/2)
            if prev and 0 <= s.timestamp-prev[0] <= .6:
                p.create_line(prev[1], prev[2], x, y, width=2, fill=c["accent3"])
            else:
                p.create_oval(x-2, y-2, x+2, y+2, fill=c["accent3"], outline="")
            prev = s.timestamp, x, y
        p.create_oval(x-3, y-3, x+3, y+3, fill=c["accent3"], outline="")
