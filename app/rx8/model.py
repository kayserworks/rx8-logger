"""RX-8 SE3P 6MT, 2026-12-29 signal map rev.01. Standard library only."""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, fields
from typing import Any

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
    return (f.channel == channel and not (f.is_extended or f.is_remote or f.is_fd or f.is_error)
            and DLC.get(f.can_id) == len(f.data) and math.isfinite(f.timestamp))


class Decoder:
    """One instance per HS-CAN stream. Each ID owns only its own fields."""
    def __init__(self):
        self.counters = {0x420: DistanceCounter(), 0x4C0: DistanceCounter()}

    def decode(self, f: CanFrame) -> dict:
        """Expects valid_frame(f, selected_channel) to be true."""
        cid, b = f.can_id, f.data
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
            return dict(coolant_240_c=b[3] - 40 if any(b) else None)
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


def compose(ts: float, selected: dict[int, tuple[float, dict]]) -> TelemetrySnapshot:
    values = {}
    for _, decoded in selected.values():
        values.update(decoded)
    if 0x201 in selected and 0x231 in selected:
        values["gear"] = estimate_gear(values["rpm"], values["speed_kph"],
                                       values["drive_231_raw"],
                                       selected[0x201][0] - selected[0x231][0])
    return TelemetrySnapshot(timestamp=ts, **values)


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

    def apply_frame(self, frame: CanFrame) -> TelemetrySnapshot:
        with self._lock:
            if not valid_frame(frame, self.decode_channel):
                return self.snapshot()
            ts = frame.timestamp
            if self._updated is not None and ts < self._latest.timestamp - 0.5:
                self._signals.clear()
                self._decoder = Decoder()
            self._signals[frame.can_id] = ts, self._decoder.decode(frame)
            self._signals = {i: entry for i, entry in self._signals.items()
                             if -0.05 <= ts - entry[0] <= (0.5 if i in SLOW else 0.2)}
            self._latest = compose(ts, self._signals)
            self._updated = time.monotonic()
            return self._latest

    def snapshot(self) -> TelemetrySnapshot:
        with self._lock:
            if self._updated is None or time.monotonic() - self._updated > 0.5:
                return TelemetrySnapshot(timestamp=self._latest.timestamp)
            return self._latest

