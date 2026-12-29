"""RX-8 PCM, ISO 15765-4, single-frame SAE J1979 service 01.

No device access here. The acquisition thread calls due() using a monotonic
clock and writes only the PID it returns, then passes incoming frames to feed().
parse_obd() is also used for passive/offline decoding independently of polling.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .model import CanFrame

PCM_RESPONSE = 0x7E8
OBD_TTL = 2.0
OBD_KEYS = (
    "obd_cat1_c", "obd_cat2_c", "obd_lambda", "obd_afr", "obd_target_lambda",
    "obd_o2_front_ma", "obd_o2_front_v", "obd_o2_rear_v", "obd_fuel_status",
    "obd_load_pct", "obd_stft_pct", "obd_ltft_pct",
)
_PAGES = (0x00, 0x20, 0x40)
# Number of data bytes after the positive SID and the single PID.
# On 06/07 a second byte (bank 3) is optional and ignored.
_SIZES = {
    0x00: (4,), 0x20: (4,), 0x40: (4,),
    0x03: (2,), 0x04: (1,), 0x06: (1, 2), 0x07: (1, 2),
    0x14: (2,), 0x15: (2,), 0x24: (4,), 0x34: (4,),
    0x3C: (2,), 0x3E: (2,), 0x44: (2,),
}
POLL_PIDS = frozenset(_SIZES)
_MEASUREMENTS = POLL_PIDS.difference(_PAGES)
_FRONT = (0x34, 0x24, 0x14)
_GAP = 0.100
_WAIT = 0.300
_RETRY_PAUSE = 0.5
_MAX_FAILURES = 2


def _single_frame(frame: CanFrame) -> bytes | None:
    if (frame.can_id != PCM_RESPONSE or frame.channel == "tx"
            or frame.is_extended or frame.is_fd or frame.is_remote or frame.is_error
            or not math.isfinite(frame.timestamp)):
        return None
    data = frame.data
    # ISO-TP SF length excludes its own byte. Allow omitted/any trailing padding.
    if not (4 <= len(data) <= 8 and 3 <= data[0] <= len(data) - 1):
        return None
    return data[1:1 + data[0]]


def parse_obd(frame: CanFrame) -> tuple[int, dict[str, float]] | None:
    """Decode only the RX-8 PCM's valid positive single-PID replies.

    The caller selects the RX channel. The request ID, other ECUs, unrelated
    services, multi-frame messages, bitmaps-as-data and bad lengths cannot
    generate measurements. Returned support pages have empty value dicts.
    """
    payload = _single_frame(frame)
    if payload is None or payload[0] != 0x41:
        return None
    pid, data = payload[1], payload[2:]
    if len(data) not in _SIZES.get(pid, ()):
        return None
    if pid in _PAGES:
        return pid, {}
    a = data[0]
    if pid == 0x03:
        return pid, {"obd_fuel_status": a}  # System 1, raw bit mask
    if pid == 0x04:
        return pid, {"obd_load_pct": a * 100 / 255}
    if pid in (0x06, 0x07):
        key = "obd_stft_pct" if pid == 0x06 else "obd_ltft_pct"
        return pid, {key: (a - 128) * 100 / 128}
    if pid in (0x14, 0x15):
        key = "obd_o2_front_v" if pid == 0x14 else "obd_o2_rear_v"
        return pid, {key: a / 200}  # Narrow-band voltage is not AFR.
    ab = int.from_bytes(data[:2], "big")
    if pid in (0x3C, 0x3E):
        key = "obd_cat1_c" if pid == 0x3C else "obd_cat2_c"
        return pid, {key: (ab - 400) / 10}  # PCM may model this temperature.
    if pid == 0x44:
        return pid, {"obd_target_lambda": ab / 32768}
    if pid in (0x24, 0x34):
        cd = int.from_bytes(data[2:4], "big")
        lam = ab / 32768
        values = {"obd_lambda": lam, "obd_afr": lam * 14.7}
        if pid == 0x34:
            values["obd_o2_front_ma"] = cd / 256 - 128
        else:
            values["obd_o2_front_v"] = cd / 8192
        return pid, values
    return None


def _hex(pids) -> str:
    return " ".join(f"{pid:02X}" for pid in sorted(set(pids))) or "なし"


class Poller:
    """One outstanding request. A new instance starts a new acquisition.

    No timer thread, catch-up bursts or automatic restart. First discover
    capabilities, following only announced continuation bits. The plan uses
    duplicate O2 slots for faster response, with per-PID rate limits even
    if only one PID is available. Failures never block normal CAN reception.
    """
    def __init__(self):
        self._probe: int | None = 0x00
        self._pending: int | None = None
        self._deadline = self._next = 0.0
        self._extended = False
        self._pages: set[int] = set()
        self._supported: set[int] = set()
        self._seen: set[int] = set()
        self._failed: dict[int, str] = {}
        self._misses: dict[int, int] = {}
        self._last: dict[int, float] = {}
        self._plan: tuple[int, ...] = ()
        self._cursor = 0
        self._halt = ""

    def _build_plan(self):
        enabled = self._supported.difference(self._failed)
        front = next((pid for pid in _FRONT if pid in enabled), None)
        order = (front, 0x15, 0x3C, 0x44, 0x03, 0x04, front, 0x15, 0x3E, 0x06, 0x07)
        self._plan = tuple(pid for pid in order if pid is not None and pid in enabled)
        self._cursor = 0

    def _page(self, base: int, mask: int):
        self._pages.add(base)
        # Bit 31 announces base + 1. Bit 0 announces the next page.
        self._supported.update(pid for pid in _MEASUREMENTS
                               if base < pid <= base + 32 and mask & (1 << (base + 32 - pid)))
        self._probe = base + 32 if base < 0x40 and mask & 1 else None
        if self._probe is None:
            self._build_plan()

    def _failure(self, now: float, reason: str, retryable: bool):
        pid = self._pending
        if pid is None:
            return
        self._pending = None
        self._misses[pid] = self._misses.get(pid, 0) + 1
        if retryable and self._misses[pid] < _MAX_FAILURES:
            if pid in _PAGES:
                self._next = max(self._next, now + _RETRY_PAUSE)
            else:
                # Back off this PID only. Other measurements can continue.
                self._last[pid] = now
            return
        self._failed[pid] = reason
        if pid in _PAGES:
            self._probe = None
        self._build_plan()

    def due(self, now: float) -> int | None:
        """Register and return a PID only when ready. Stop polling on write error."""
        if self._halt or not math.isfinite(now):
            return None
        if self._pending is not None:
            if now < self._deadline:
                return None
            self._failure(now, "応答なし", True)
        if now < self._next:
            return None
        pid = self._probe
        if pid is None:
            for _ in range(len(self._plan)):
                candidate = self._plan[self._cursor]
                self._cursor = (self._cursor + 1) % len(self._plan)
                interval = (0.20 if candidate in _FRONT else 0.30 if candidate == 0x15
                            else 0.4 if candidate == 0x44 else 0.8)
                if self._misses.get(candidate):
                    interval = max(interval, _RETRY_PAUSE)
                if now >= self._last.get(candidate, -math.inf) + interval:
                    pid = candidate
                    break
            if pid is None:
                return None
        self._pending = pid
        self._extended = False
        self._last[pid] = now
        self._deadline = now + _WAIT
        self._next = now + _GAP
        return pid

    def feed(self, frame: CanFrame, now: float) -> None:
        """Only the expected reply can complete a request or alter the plan."""
        pid = self._pending
        if (pid is None or frame.can_id != PCM_RESPONSE or frame.channel != "can0"
                or not self._last[pid] <= now < self._deadline):
            return
        payload = _single_frame(frame)
        if payload is None:
            return
        if len(payload) == 3 and payload[:2] == b"\x7f\x01":
            nrc = payload[2]
            if nrc == 0x78:  # Response pending. Repeated 78 must not extend forever.
                if not self._extended:
                    self._extended = True
                    self._deadline = now + 5.0
                return
            if nrc == 0x11:  # Service not supported
                self._halt = "Mode 01 非対応"
            if nrc == 0x21:  # Busy, repeat request
                self._next = max(self._next, now + _RETRY_PAUSE)
            self._failure(now, f"拒否 {nrc:02X}", nrc == 0x21)
            return
        decoded = parse_obd(frame)
        if decoded is None or decoded[0] != pid:
            return
        self._pending = None
        self._misses.pop(pid, None)
        if pid in _PAGES:
            self._page(pid, int.from_bytes(payload[2:6], "big"))
        else:
            self._seen.add(pid)

    @property
    def stopped(self) -> bool:
        """True if no further requests can be sent during this acquisition."""
        return bool(self._halt) or (self._probe is None and not self._plan)

    def summary(self) -> str:
        """Short status for the live UI; call on the acquisition thread."""
        if self._halt:
            return f"OBD停止　{self._halt}"
        if self._probe is not None:
            return f"OBD 対応PID確認中　{self._probe:02X}"
        if not self._pages:
            return "OBD停止　7E8 / 00 " + self._failed.get(0, "応答なし")
        if not self._plan:
            message = "OBD停止　照会可能なPIDなし"
        else:
            message = f"OBD 照会中　{_hex(self._plan)}"
        if self._failed:
            message += f"　除外 {_hex(self._failed)}"
        return message

    def details(self) -> str:
        """Diagnostic details. Distinguish unprobed pages from advertised zeros."""
        unavailable = set()
        for pid in _MEASUREMENTS - self._supported:
            page = (pid - 1) // 32 * 32
            if page in self._pages or (self._probe is None and self._pages
                                      and not any(p in self._failed for p in _PAGES)):
                unavailable.add(pid)
        unknown = _MEASUREMENTS - unavailable - self._supported
        failures = "、".join(f"{pid:02X} {why}" for pid, why in sorted(self._failed.items()))
        return "\n".join((self.summary(), f"対応　{_hex(self._supported)}",
                          f"受信済み　{_hex(self._seen)}", f"非対応　{_hex(unavailable)}",
                          f"未確認　{_hex(unknown)}", f"除外理由　{failures or 'なし'}"))
