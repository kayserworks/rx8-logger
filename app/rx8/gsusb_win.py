"""SH-C31x WinUSB transport. Classic HS-CAN RX only, no bulk-out API."""
from __future__ import annotations

from struct import pack, unpack, unpack_from
import time
from .model import CanFrame

VID, PID = 0x1D50, 0x606F
REVISIONS = {0x0200, 0x0215, 0x0217}
LISTEN_ONLY = 1
MODE = 2
BITRATE = 500_000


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
    if echo != 0xFFFFFFFF or channel != 0:
        return None
    if flags & 1:
        raise RuntimeError("アダプターの受信バッファがあふれた。ログに欠測あり")
    if dlc > 8 or flags & 2:
        raise ValueError("Classic CAN以外のデータを検出")
    extended, remote, error = (bool(ident & bit) for bit in (0x80000000, 0x40000000, 0x20000000))
    arb = ident & 0x1FFFFFFF
    if not extended and not error and arb > 0x7FF:
        raise ValueError("標準フレームのIDが不正")
    return CanFrame(ts, "can0", arb, b"" if remote else bytes(raw[12:12+dlc]),
                    extended, remote, False, error)


class GsUsbListener:
    def __init__(self):
        self.device = None
        self._started = False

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
        self._write_control(0, pack("<I", 0xBEEF))
        caps = unpack("<10I", dev.ctrl_transfer(0xC1, 4, 0, 0, 40, timeout=1000))
        timing = _timing(caps)
        self._write_control(MODE, pack("<II", 0, 0))
        self._write_control(1, timing)
        self._started = True  # a failed START transfer also needs a cleanup attempt
        self._write_control(MODE, pack("<II", 1, LISTEN_ONLY))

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
        try:
            packet = self.device.read(0x81, 64, timeout=50)
        except self.usb.core.USBTimeoutError:
            return None
        return _parse_packet(packet, time.time())

    def __exit__(self, exc_type, exc, traceback):
        if self.device is None:
            return
        try:
            if self._started:
                self._write_control(MODE, pack("<II", 0, 0))
        except Exception:
            if exc_type is None:
                raise
        finally:
            self.usb.util.dispose_resources(self.device)
            self._started = False
            self.device = None
