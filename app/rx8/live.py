"""Single-reader HS-CAN loop. No calls to USB during CSV replay."""
from __future__ import annotations

import time

from .gsusb_win import GsUsbListener
from .model import valid_frame
from .obd import Poller


def capture(active, stop, record, status, *, transport=GsUsbListener, clock=time.monotonic):
    """record(frame), status(short_text, extra_text) execute on the reader thread.

    The transport never leaves the reader thread. A failed diagnostic session
    is reset before reopening in listen-only. Capture errors propagate so a
    discontinuity or device error cannot be mistaken for a complete recording.
    """
    fallback = ""
    while not stop.is_set():
        with transport(active=active) as dev:
            if not active:
                status("CAN受信のみ   /   Listen Only", fallback or "送信なし　受信した 7E8 の応答は自動で換算")
                while not stop.is_set():
                    frame = dev.recv()
                    if frame is not None:
                        record(frame)
                return
            poller = Poller()
            seen = {}
            last_text = None
            next_status = 0.0
            status("CAN ＋ OBD   /   車両待ち", "201 と 240 または 420 を受信してから対応 PID を確認")
            while not stop.is_set():
                try:
                    frame = dev.recv()
                except TimeoutError as exc:
                    fallback = f"USB送信を確認できず停止　{exc}"
                    break
                now = clock()
                if frame is not None:
                    record(frame)
                    if frame.is_error:
                        fallback = "CANエラーを検出したため診断を停止"
                        break
                    if (not frame.is_extended and not frame.is_remote and
                            frame.can_id in (0x7DF, 0x7E0)):
                        fallback = "他の診断要求を検出　機器の重複を避けるため診断を停止"
                        break
                    if frame.can_id in (0x201, 0x240, 0x420) and valid_frame(frame):
                        seen[frame.can_id] = now
                    if frame.can_id == 0x7E8:
                        poller.feed(frame, now)
                if stop.is_set():
                    return
                # Require fresh, correctly sized standard frames from this bus.
                awake = (now - seen.get(0x201, -1e9) < .15 and
                         any(now - seen.get(i, -1e9) < .35 for i in (0x240, 0x420)))
                if awake:
                    pid = poller.due(now)
                    if poller.stopped:
                        fallback = poller.details()
                        break
                    if pid is not None and not stop.is_set():
                        try:
                            tx = dev.send_pid(pid)
                        except Exception as exc:
                            fallback = f"PID {pid:02X} 送信エラー　{exc}"
                            break
                        record(tx)
                if now >= next_status:
                    next_status = now + .20
                    text = (("CAN ＋ OBD   /   " + poller.summary(), poller.details()) if awake else
                            ("CAN ＋ OBD   /   車両待ち", "照会待機中　IG と HS-CAN の受信を確認"))
                    if text != last_text:
                        status(*text)
                        last_text = text
        if stop.is_set():
            return
        active = False
        fallback = "OBD停止・受信専用に再接続（切替時に欠測あり）　" + fallback
        status("OBD停止   /   Listen Only に切替中", fallback)
