"""RX-8 SE3P 6MT, 2026-12-29 signal map plus Mode 01 diagnostics."""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, fields
from typing import Any

from .x1 import X1Decoder, decode_payload
from .obd import OBD_TTL, PCM_RESPONSE as PCM_REPLY, parse_obd

GEAR_CENTERS = (136.14, 82.03, 55.52, 42.82, 36.05, 30.43)
# Only the standard Classic CAN frames observed in the 500 kbit/s captures.
DLC = {0x081: 4, 0x201: 8, 0x203: 7, 0x212: 7, 0x215: 8, 0x231: 5,
       0x240: 8, 0x250: 8, 0x420: 7, 0x430: 7, 0x4B0: 8, 0x4B1: 8, 0x4C0: 1}
SLOW = frozenset((0x240, 0x250, 0x420, 0x4C0))
EPS = 0.0000005  # UNIX float timestamp rounding at microsecond boundaries


@dataclass(frozen=True)
class CanFrame:
    timestamp: float
    channel: str
    can_id: int
    data: bytes
    is_extended: bool = False
    is_remote: bool = False
    is_fd: bool = False
    is_error: bool = False
    # A validated CSV record, never a physical CAN frame.
    is_x1_summary: bool = False


@dataclass(frozen=True)
class TelemetrySnapshot:
    timestamp: float = 0.0
    speed_kph: float | None = None
    rpm: float | None = None
    coolant_c: int | None = None
    coolant_240_c: int | None = None
    iat_est_c: int | None = None
    gear: str = "--"
    brake: bool | None = None
    brake_203: bool | None = None
    park_est: bool | None = None
    steering_raw: int | None = None
    drive_231_raw: int | None = None
    wheel_b0_kph: float | None = None
    wheel_b2_kph: float | None = None
    wheel_b4_kph: float | None = None
    wheel_b6_kph: float | None = None
    wheel_4b1_b0_kph: float | None = None
    wheel_4b1_b2_kph: float | None = None
    wheel_4b1_b4_kph: float | None = None
    wheel_4b1_b6_kph: float | None = None
    trip_est_m: float | None = None
    trip_4c0_est_m: float | None = None
    counter_420_raw: int | None = None
    counter_4c0_raw: int | None = None
    b6_201_raw: int | None = None
    b6_215_raw: int | None = None
    b6_250_raw: int | None = None
    u45_250_raw: int | None = None
    b0_430_raw: int | None = None
    # 0x240 candidates are kept separate from the verified Mode 01 PIDs.
    fuel_status_est: int | None = None
    load_est_pct: float | None = None
    stft_est_pct: float | None = None
    ltft_est_pct: float | None = None
    obd_cat1_c: float | None = None
    obd_cat2_c: float | None = None
    obd_lambda: float | None = None
    obd_afr: float | None = None
    obd_target_lambda: float | None = None
    obd_o2_front_ma: float | None = None
    obd_o2_front_v: float | None = None
    obd_o2_rear_v: float | None = None
    obd_fuel_status: int | None = None
    obd_load_pct: float | None = None
    obd_stft_pct: float | None = None
    obd_ltft_pct: float | None = None
    # Per-PID elapsed time at the row's timestamp. Blank when expired.
    obd_age_03_ms: float | None = None
    obd_age_04_ms: float | None = None
    obd_age_06_ms: float | None = None
    obd_age_07_ms: float | None = None
    obd_age_14_ms: float | None = None
    obd_age_15_ms: float | None = None
    obd_age_24_ms: float | None = None
    obd_age_34_ms: float | None = None
    obd_age_3c_ms: float | None = None
    obd_age_3e_ms: float | None = None
    obd_age_44_ms: float | None = None

    # The five-PID reply is kept separate from normal CAN and its own timing.
    obd_rpm: float | None = None
    obd_speed_kph: float | None = None
    obd_coolant_c: float | None = None
    obd_maf_g_s: float | None = None
    obd_age_0c_ms: float | None = None
    obd_age_0d_ms: float | None = None
    obd_age_05_ms: float | None = None
    obd_age_10_ms: float | None = None
    x1_complete: bool = False

    def to_json_dict(self) -> dict[str, Any]:
        return vars(self).copy()


SNAPSHOT_FIELDS = tuple(f.name for f in fields(TelemetrySnapshot))


def snapshot_row(snap: TelemetrySnapshot) -> tuple:
    """One format across Pi sessions, PC exports, and the offline converter."""
    return (f"{snap.timestamp:.6f}",) + tuple(
        "" if value is None or value == "--" else int(value) if isinstance(value, bool) else value
        for value in (getattr(snap, key) for key in SNAPSHOT_FIELDS[1:])
    )


def estimate_gear(rpm, speed, drive, skew: float) -> str:
    if (rpm is None or speed is None or speed <= 15 or drive != 0xFF
            or abs(skew) > 0.020 + EPS):
        return "--"
    ratio = rpm / speed
    best = min(range(6), key=lambda j: abs(ratio / GEAR_CENTERS[j] - 1))
    return str(best + 1) if abs(ratio / GEAR_CENTERS[best] - 1) <= 0.02 + 1e-12 else "--"


class DistanceCounter:
    """Sum only valid consecutive increments. Never connect across log gaps."""
    def __init__(self):
        self.prev = None
        self.counts = 0

    def feed(self, ts: float, raw: int) -> float | None:
        last = self.prev
        self.prev = (ts, raw) if 1 <= raw <= 254 else None
        if not self.prev or not last or not 0.075 - EPS <= ts - last[0] <= 0.125 + EPS:
            return None
        step = (raw - last[1]) % 254
        if step > 32:  # reset / implausible jump in a single 100 ms interval
            return None
        self.counts += step
        return self.counts * 392 / 1000


def valid_frame(f: CanFrame, channel: str = "can0") -> bool:
    """Standalone signals only. Use Decoder.decode for stream reassembly."""
    if (f.channel != channel or f.is_x1_summary or f.is_extended or f.is_remote or f.is_fd or f.is_error
            or not math.isfinite(f.timestamp)):
        return False
    if f.can_id == PCM_REPLY:
        decoded = parse_obd(f)
        return bool(decoded and decoded[1])
    return DLC.get(f.can_id) == len(f.data)


class Decoder:
    """One instance per stream. Diagnostic samples are keyed by PID, not CAN ID."""
    def __init__(self):
        self.counters = {0x420: DistanceCounter(), 0x4C0: DistanceCounter()}
        self._obd: dict[int, tuple[float, dict]] = {}
        self._x1 = X1Decoder()
        self.x1_payload: bytes | None = None

    def obd_at(self, ts: float) -> dict:
        """Last available reply per PID, with age measured in capture time."""
        if not self._obd:
            return {}
        result = {}
        # 14 and 24 can both supply front voltage. Likewise 24 and 34 supply
        # lambda and AFR. Apply the most recent reading of each field last.
        for pid, (stamp, values) in sorted(self._obd.items(), key=lambda item: item[1][0]):
            dt = ts - stamp
            if 0 <= dt <= OBD_TTL + EPS:
                result.update(values)
                result[f"obd_age_{pid:02x}_ms"] = round(1000 * dt, 3)
        return result

    def decode(self, f: CanFrame, channel: str = "can0") -> dict:
        """Consume a stream in order, including errors and partial ISO-TP frames."""
        self.x1_payload = None
        if f.channel != channel or f.channel == "tx":
            return {}
        cid, b = f.can_id, f.data
        if f.is_x1_summary:
            self._x1.reset()
            if (cid != PCM_REPLY or not math.isfinite(f.timestamp) or f.is_error
                    or f.is_extended or f.is_remote or f.is_fd):
                return {}
            group = decode_payload(b)
        else:
            group = self._x1.feed(f)
        if group:
            self.x1_payload = b if f.is_x1_summary else self._x1.last_payload
            for pid, values in group.items():
                self._obd[pid] = f.timestamp, values
            return {k: v for values in group.values() for k, v in values.items()}
        if cid == PCM_REPLY:
            decoded = parse_obd(f)
            if not decoded or not decoded[1]:
                return {}
            pid, values = decoded
            # On a timestamp tie the newest arrival wins across shared fields.
            self._obd.pop(pid, None)
            self._obd[pid] = f.timestamp, values
            return values.copy()
        if not valid_frame(f, channel):
            return {}
        if cid == 0x201:
            v = b[4] * 256 + b[5]
            return dict(rpm=(b[0] * 256 + b[1]) / 4,
                        speed_kph=None if v < 10000 or v == 65535 else (v - 10000) / 100,
                        b6_201_raw=b[6])
        if cid == 0x212:
            return dict(brake=bool(b[5] & 8), park_est=bool(b[4] & 0x40))
        if cid == 0x203:
            return dict(brake_203=not bool(b[5] & 1))
        if cid == 0x081:
            return dict(steering_raw=int.from_bytes(b[2:4], "big", signed=True))
        if cid == 0x231:
            return dict(drive_231_raw=b[0])
        if cid == 0x420:
            return dict(coolant_c=b[0] - 40, counter_420_raw=b[1],
                        trip_est_m=self.counters[cid].feed(f.timestamp, b[1]))
        if cid == 0x4C0:
            return dict(counter_4c0_raw=b[0],
                        trip_4c0_est_m=self.counters[cid].feed(f.timestamp, b[0]))
        if cid == 0x240:
            if not any(b):
                return dict(coolant_240_c=None, fuel_status_est=None, load_est_pct=None,
                            stft_est_pct=None, ltft_est_pct=None)
            return dict(coolant_240_c=b[3] - 40, fuel_status_est=b[0],
                        load_est_pct=b[2] * 100 / 255,
                        stft_est_pct=(b[4] - 128) * 100 / 128,
                        ltft_est_pct=(b[5] - 128) * 100 / 128)
        if cid == 0x250:
            if not any(b):
                return dict(iat_est_c=None, b6_250_raw=None, u45_250_raw=None)
            return dict(iat_est_c=b[3] - 40, b6_250_raw=b[6], u45_250_raw=b[4] * 256 + b[5])
        if cid == 0x215:
            return dict(b6_215_raw=b[6])
        if cid == 0x430:
            return dict(b0_430_raw=b[0])
        if cid in (0x4B0, 0x4B1):
            prefix, offset = ("wheel_", 10000) if cid == 0x4B0 else ("wheel_4b1_", 0)
            result = {}
            for n in (0, 2, 4, 6):
                word = b[n] * 256 + b[n+1]
                result[f"{prefix}b{n}_kph"] = (word - offset) / 100 if offset <= word < 65535 else None
            return result
        raise ValueError(f"Unmapped ID {cid:#x}")


def compose(ts: float, selected: dict[int, tuple[float, dict]],
            obd: dict | None = None, *, x1_complete=False) -> TelemetrySnapshot:
    values = dict(obd) if obd else {}
    for _, decoded in selected.values():
        values.update(decoded)
    if 0x201 in selected and 0x231 in selected:
        values["gear"] = estimate_gear(values["rpm"], values["speed_kph"],
                                       values["drive_231_raw"],
                                       selected[0x201][0] - selected[0x231][0])
    return TelemetrySnapshot(timestamp=ts, x1_complete=x1_complete, **values)


class TelemetryState:
    """Thread-safe rolling telemetry, with independent expiry for each source ID."""
    def __init__(self, decode_channel: str = "can0") -> None:
        self._lock = threading.RLock()
        self.decode_channel = decode_channel
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._latest = TelemetrySnapshot()
            self._decoder = Decoder()
            self._signals: dict[int, tuple[float, dict]] = {}
            self._updated = None

    def ingest(self, frame: CanFrame) -> tuple[TelemetrySnapshot, bytes | None] | None:
        """Return an update only for complete data. Preserve the exact X1 payload."""
        with self._lock:
            if frame.channel != self.decode_channel:
                return None
            ts = frame.timestamp
            if self._updated is not None and ts < self._latest.timestamp - 0.05:
                self.reset()
            decoded = self._decoder.decode(frame, self.decode_channel)
            if not decoded:
                return None
            if frame.can_id != PCM_REPLY:
                self._signals[frame.can_id] = ts, decoded
            self._signals = {i: entry for i, entry in self._signals.items()
                             if -0.05 <= ts - entry[0] <= (0.5 if i in SLOW else 0.2)}
            payload = self._decoder.x1_payload
            self._latest = compose(ts, self._signals, self._decoder.obd_at(ts),
                                   x1_complete=payload is not None)
            self._updated = time.monotonic()
            return self._latest, payload

    def apply_frame(self, frame: CanFrame) -> TelemetrySnapshot:
        event = self.ingest(frame)
        return event[0] if event else self.snapshot(frame.timestamp if frame.channel == self.decode_channel else None)

    def snapshot(self, playback_time: float | None = None) -> TelemetrySnapshot:
        with self._lock:
            # A slow replay must age values on the recording clock, not wall time.
            if self._updated is None:
                return TelemetrySnapshot()
            age = (time.monotonic() - self._updated if playback_time is None
                   else playback_time - self._latest.timestamp)
            if age > 0.5:
                return TelemetrySnapshot(timestamp=self._latest.timestamp)
            return self._latest
