"""Passive ISO-TP reconstruction for the LUFI X1 five-PID Mode 01 display.

The tester already on the bus supplies flow control. This module only consumes
frames and returns complete measurements at the final consecutive frame.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

from .obd import PCM_RESPONSE

if TYPE_CHECKING:
    from .model import CanFrame

# PID: (data bytes, field, divisor, offset in raw units)
_FIELDS = {
    0x0C: (2, "obd_rpm", 4, 0),
    0x0D: (1, "obd_speed_kph", 1, 0),
    0x05: (1, "obd_coolant_c", 1, 40),
    0x10: (2, "obd_maf_g_s", 100, 0),
    0x3C: (2, "obd_cat1_c", 10, 400),
}
_MAX_SPAN = 0.100  # Seconds, first to last frame, using capture time.
Readings = dict[int, dict[str, float]]


def decode_payload(payload: bytes) -> Readings | None:
    """Require exactly one instance of each known PID, in any order."""
    if len(payload) != 14 or payload[0] != 0x41:
        return None
    result: Readings = {}
    pos = 1
    while pos < len(payload):
        pid = payload[pos]
        pos += 1
        if pid not in _FIELDS or pid in result:
            return None
        size, field, scale, offset = _FIELDS[pid]
        if pos + size > len(payload):
            return None
        raw = int.from_bytes(payload[pos:pos + size], "big")
        result[pid] = {field: (raw - offset) / scale}
        pos += size
    return result if len(result) == len(_FIELDS) else None


class X1Decoder:
    """One selected RX channel. Reset when the capture source changes."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.last_payload: bytes | None = None
        self._partial = b""
        self._channel = ""
        self._start = self._last = 0.0

    def feed(self, frame: CanFrame) -> Readings | None:
        """Accept Classic CAN FF, CF1, CF2. Never emit partial readings."""
        if frame.channel == "tx":
            return None
        now = frame.timestamp
        if frame.is_error or not math.isfinite(now):
            self.reset()
            return None
        if self._partial:
            if frame.channel != self._channel or now < self._last or now > self._start + _MAX_SPAN:
                self.reset()
            else:
                self._last = now
        if frame.is_extended or frame.is_remote or frame.is_fd:
            return None

        data = frame.data
        # A new functional or physical request supersedes incomplete data.
        # Observing the X1's own flow control (0x30) is optional.
        if frame.can_id == 0x7DF or (frame.can_id == 0x7E0 and data[:1] != b"\x30"):
            self.reset()
            return None
        if frame.can_id != PCM_RESPONSE:
            return None
        if len(data) == 8 and data[:3] == b"\x10\x0e\x41":
            self._partial = data[2:]
            self._channel = frame.channel
            self._start = self._last = now
            return None
        if len(self._partial) == 6 and len(data) == 8 and data[0] == 0x21:
            self._partial += data[1:]
            return None
        if len(self._partial) == 13 and 2 <= len(data) <= 8 and data[0] == 0x22:
            # Only one byte remains. Ignore any CAN padding.
            payload = self._partial + data[1:2]
            self.reset()
            readings = decode_payload(payload)
            if readings:
                self.last_payload = payload
            return readings
        # Includes single frames, bad lengths, duplicate or missing CFs.
        self.reset()
        return None
