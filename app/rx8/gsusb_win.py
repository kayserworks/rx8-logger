"""SH-C31x WinUSB transport. Listen Only by default, optional Mode 01 reads.

Use from one worker, alternating recv() and send_pid(). See the DSD TECH
SH-C31G examples/README.md on queue retention, and Linux gs_usb.c for the
classic gs_host_frame wire layout and feature bits.
"""
from __future__ import annotations

from itertools import count
from struct import pack, unpack, unpack_from
import time
from .model import CanFrame

VID, PID = 0x1D50, 0x606F
TX_REVISIONS = frozenset((0x0215, 0x0217))  # v1.5+ flushes TX on MODE_RESET
REVISIONS = TX_REVISIONS | {0x0200}
LISTEN_ONLY = 1
ONE_SHOT = 1 << 3
MODE = 2
BITRATE = 500_000
EP_IN, EP_OUT = 0x81, 0x02
RX_TOKEN = 0xFFFFFFFF
OBD_ID = 0x7DF
READ_PIDS = frozenset((0x00, 0x20, 0x40, 0x03, 0x04, 0x06, 0x07,
                       0x14, 0x15, 0x24, 0x34, 0x3C, 0x3E, 0x44))
_TOKENS = count()  # Keep rolling across opens: USB can still deliver a stale echo.


class AckTimeout(TimeoutError):
    """No matching USB transmit echo. An ECU response is a separate event."""


def _check_endpoints(dev):
    interface = dev.get_active_configuration()[(0, 0)]
    bulk = {ep.bEndpointAddress for ep in interface
            if ep.bmAttributes & 3 == 2 and ep.wMaxPacketSize == 64}
    if not {EP_IN, EP_OUT} <= bulk:
        raise RuntimeError("SH-C31GのUSB入出力端点を確認できない。OBD送信を中止")


def _timing(caps: tuple[int, ...]) -> bytes:
    features, clock, t1min, t1max, t2min, t2max, sjw_max, brp_min, brp_max, step = caps
    if not features & LISTEN_ONLY:
        raise RuntimeError("Listen Only非対応。受信を開始しなかった")
    # Same nominal timing as 170 MHz python-can calculation (87.5% target).
    brp, t1, t2, sjw = 20, 14, 2, min(2, sjw_max)
    if (clock != BITRATE * brp * (1 + t1 + t2) or not t1min <= t1 <= t1max or
            not t2min <= t2 <= t2max or not brp_min <= brp <= brp_max or
            step == 0 or (brp - brp_min) % step or not sjw):
        raise RuntimeError(f"SH-C31Gの500 kbps設定を確認できない (CAN clock {clock} Hz)")
    return pack("<5I", 1, t1 - 1, t2, sjw, brp)


def _parse_packet(raw, ts: float) -> CanFrame | None:
    if len(raw) not in (20, 24):
        raise ValueError(f"gs_usbのパケット長が異常 ({len(raw)} bytes)")
    echo, ident, dlc, channel, flags, _ = unpack_from("<IIBBBB", raw)
    if channel != 0:
        return None
    if flags & 1:
        raise RuntimeError("アダプターの受信バッファがあふれた。ログに欠測あり")
    if echo != RX_TOKEN:
        return None
    if dlc > 8 or flags & 2:
        raise ValueError("Classic CAN以外のデータを検出")
    extended, remote, error = (bool(ident & bit) for bit in (0x80000000, 0x40000000, 0x20000000))
    arb = ident & 0x1FFFFFFF
    if not extended and not error and arb > 0x7FF:
        raise ValueError("標準フレームのIDが不正")
    return CanFrame(ts, "can0", arb, b"" if remote else bytes(raw[12:12+dlc]),
                    extended, remote, False, error)


class GsUsbListener:
    def __init__(self, active: bool = False):
        if type(active) is not bool:
            raise TypeError("OBDモードの選択には真偽値が必要")
        self._active = active
        self.device = None
        self._started = False
        self._tx_enabled = False
        self._pending = None

    def _write_control(self, req, buf):
        size = self.device.ctrl_transfer(0x41, req, 0, 0, buf, timeout=1000)
        if size != len(buf):
            raise OSError(f"gs_usb設定が完了しなかった (request {req})")

    def _configure(self):
        dev = self.device
        product = (dev.product or "").strip()
        if product != "SH-C31x" or int(dev.bcdDevice) not in REVISIONS:
            raise RuntimeError(f"対象外のUSB機器 {product!r} REV_{dev.bcdDevice:04X}。"
                               "SH-C31x の対応FWを確認。通常モードには切り替えない")
        if self._active:
            if int(dev.bcdDevice) not in TX_REVISIONS:
                raise RuntimeError("OBD送信には SH-C31x REV_0215 / 0217 が必要。"
                                   "REV_0200 は受信のみ対応")
            _check_endpoints(dev)
        self._write_control(0, pack("<I", 0xBEEF))
        caps = unpack("<10I", dev.ctrl_transfer(0xC1, 4, 0, 0, 40, timeout=1000))
        timing = _timing(caps)
        self._write_control(MODE, pack("<II", 0, 0))
        self._write_control(1, timing)
        self._started = True  # a failed START transfer also needs a cleanup attempt
        flags = (caps[0] & ONE_SHOT) if self._active else LISTEN_ONLY
        self._write_control(MODE, pack("<II", 1, flags))
        self._tx_enabled = self._active

    def __enter__(self):
        try:
            import usb.core
            import usb.util
            import libusb_package
        except ImportError as exc:
            raise RuntimeError("同梱の起動用CMDを使用。ソース実行時は requirements.txt を確認") from exc
        self.usb = usb
        backend = libusb_package.get_libusb1_backend()
        if backend is None:
            raise RuntimeError("libusbが見つからない。ZIPをフォルダごと展開してから起動")
        devices = list(usb.core.find(find_all=True, idVendor=VID, idProduct=PID, backend=backend))
        if not devices:
            raise RuntimeError("SH-C31Gが見つからない。USB接続、WinUSB、diCANの終了を確認")
        if len(devices) != 1:
            for dev in devices:
                usb.util.dispose_resources(dev)
            raise RuntimeError("同じUSB IDの機器が複数ある。使用するSH-C31Gを1台だけ接続")
        self.device = devices[0]
        try:
            usb.util.claim_interface(self.device, 0)
            self._configure()
            return self
        except Exception as exc:
            self.__exit__(type(exc), exc, None)
            if isinstance(exc, usb.core.USBError):
                raise RuntimeError(f"USBを開けない。diCANを終了しWinUSBを確認 ({exc})") from exc
            raise

    def recv(self) -> CanFrame | None:
        if self._pending is not None and time.monotonic() >= self._pending[2]:
            self._tx_enabled = False
            raise AckTimeout("0.5秒以内にUSBの送信エコーを確認できない")
        try:
            packet = self.device.read(EP_IN, 64, timeout=50)
        except self.usb.core.USBTimeoutError:
            return None
        frame = _parse_packet(packet, time.time())
        if frame is None and self._pending is not None:
            # Ignore stale echoes, including ones already queued by USB during RESET.
            token, ident, dlc, channel, flags, _ = unpack_from("<IIBBBB", packet)
            if ((token, ident, dlc, channel) == (self._pending[0], OBD_ID, 8, 0)
                    and not (flags & 2) and bytes(packet[12:20]) == self._pending[1]):
                self._pending = None
        return frame

    def send_pid(self, pid: int) -> CanFrame:
        """Queue one fixed OBD current-data request and return its TX log entry.

        The caller schedules requests. Never queue behind a missing echo, retry
        a failed USB transfer, or block the receive loop waiting for an ECU.
        """
        if not self._tx_enabled or self.device is None:
            raise RuntimeError("OBD送信モードで接続されていない")
        if type(pid) is not int or pid not in READ_PIDS:
            raise ValueError("このPIDはOBD読取対象外")
        if self._pending is not None:
            self._tx_enabled = False
            raise AckTimeout("前回のUSB送信エコーが未確認のため、次の要求を中止")
        data = bytes((2, 1, pid, 0, 0, 0, 0, 0))
        token = next(_TOKENS) % 10
        wire = pack("<IIBBBB8s", token, OBD_ID, 8, 0, 0, 0, data)
        ts = time.time()
        self._pending = (token, data, time.monotonic() + 0.5)
        try:
            if self.device.write(EP_OUT, wire, timeout=50) != len(wire):
                raise OSError("OBD要求のUSB転送が完了しなかった")
        except Exception:
            self._tx_enabled = False
            raise
        return CanFrame(ts, "tx", OBD_ID, data)

    def __exit__(self, exc_type, exc, traceback):
        self._tx_enabled = False
        self._pending = None
        if self.device is None:
            return
        try:
            if self._started:
                self._write_control(MODE, pack("<II", 0, 0))
        except Exception:
            if exc_type is None:
                raise
        finally:
            dev = self.device
            self._started = False
            self.device = None
            self.usb.util.dispose_resources(dev)
