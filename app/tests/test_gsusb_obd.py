"""Host transport tests without loading a USB backend or connecting to a bus."""
from array import array
from struct import pack, unpack
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from rx8.gsusb_win import AckTimeout, GsUsbListener


def endpoint(address, kind=2, size=64):
    return SimpleNamespace(bEndpointAddress=address, bmAttributes=kind,
                           wMaxPacketSize=size)


class BulkTests(unittest.TestCase):
    def make(self, active=True, rev=0x0217, caps=1, endpoints=None, fail_start=False):
        bus = GsUsbListener(active=active)
        dev = bus.device = Mock(product="SH-C31x", bcdDevice=rev)
        bus.usb = Mock()
        bus.usb.core.USBTimeoutError = TimeoutError
        ep = [endpoint(0x81), endpoint(0x02)] if endpoints is None else endpoints
        dev.get_active_configuration.return_value = {(0, 0): ep}
        dev.write.return_value = 20

        def control(rt, req, value, idx, data, timeout):
            if req == 4:
                return pack("<10I", caps, 170000000, 1, 256, 1, 128, 128, 1, 512, 1)
            if req == 2 and fail_start and data[0]:
                return 0
            return len(data)

        dev.ctrl_transfer.side_effect = control
        self.addCleanup(bus.__exit__, None, None, None)
        return bus, dev

    def modes(self, dev):
        return [unpack("<II", call.args[4]) for call in dev.ctrl_transfer.call_args_list
                if call.args[1] == 2]

    def test_passive_and_closed_cannot_send(self):
        with self.assertRaises(TypeError):
            GsUsbListener(active="False")
        for active in (True, False):
            bus, dev = self.make(active=active)
            with self.assertRaises(RuntimeError):
                bus.send_pid(0)
            bus._configure()
            if not active:
                with self.assertRaises(RuntimeError):
                    bus.send_pid(0)
                dev.get_active_configuration.assert_not_called()
            bus.__exit__(None, None, None)
            with self.assertRaises(RuntimeError):
                bus.send_pid(0)
            dev.write.assert_not_called()
            self.assertEqual(self.modes(dev), [(0, 0), (1, int(not active)), (0, 0)])

    def test_queue_retaining_legacy_fw_is_receive_only(self):
        bus, dev = self.make(rev=0x0200)
        with self.assertRaisesRegex(RuntimeError, "REV_0200"):
            bus._configure()
        dev.ctrl_transfer.assert_not_called()
        bus, dev = self.make(active=False, rev=0x0200)
        bus._configure()
        self.assertEqual(self.modes(dev)[-1], (1, 1))

    def test_fail_closed_on_bad_capabilities(self):
        for endpoints in ([], [endpoint(0x81)], [endpoint(0x81), endpoint(0x01)],
                          [endpoint(0x81), endpoint(2, kind=3)],
                          [endpoint(0x81), endpoint(2, size=32)]):
            bus, dev = self.make(endpoints=endpoints)
            with self.assertRaises(RuntimeError):
                bus._configure()
            dev.ctrl_transfer.assert_not_called()
        bus, dev = self.make(caps=0)
        with self.assertRaises(RuntimeError):
            bus._configure()
        self.assertFalse(self.modes(dev))

    def test_failed_start_still_resets(self):
        bus, dev = self.make(fail_start=True)
        with self.assertRaises(OSError):
            bus._configure()
        with self.assertRaises(RuntimeError):
            bus.send_pid(0)
        bus.__exit__(None, None, None)
        self.assertEqual(self.modes(dev)[-1], (0, 0))
        dev.write.assert_not_called()

    def test_fixed_payload_and_echo(self):
        bus, dev = self.make(rev=0x0215, caps=0xFFFF)
        bus._configure()
        self.assertEqual(self.modes(dev)[-1], (1, 8))  # ONE_SHOT only
        allowed = {0, 0x20, 0x40, 3, 4, 6, 7, 0x14, 0x15, 0x24, 0x34, 0x3C, 0x3E, 0x44}
        for bad in [*sorted(set(range(256)) - allowed), -1, 256, False, 0.0, "34"]:
            with self.assertRaises(ValueError):
                bus.send_pid(bad)
        dev.write.assert_not_called()
        for pid in sorted(allowed):
            with patch("rx8.gsusb_win.time.time", return_value=123.5):
                tx = bus.send_pid(pid)
            payload = bytes((2, 1, pid, 0, 0, 0, 0, 0))
            self.assertEqual((tx.timestamp, tx.can_id, tx.channel, tx.data),
                             (123.5, 0x7DF, "tx", payload))
            self.assertFalse(tx.is_extended or tx.is_remote or tx.is_fd or tx.is_error)
            ep, wire = dev.write.call_args.args
            self.assertEqual(ep, 0x02)
            self.assertEqual(dev.write.call_args.kwargs["timeout"], 50)
            token, ident, size, ch, flags, reserved, data = unpack("<IIBBBB8s", wire)
            self.assertIn(token, range(10))
            self.assertEqual((ident, size, ch, flags, reserved, data),
                             (0x7DF, 8, 0, 0, 0, payload))
            dev.read.return_value = array("B", wire + bytes(4))
            self.assertIsNone(bus.recv())  # echo is not a received frame
        self.assertEqual(dev.write.call_count, len(allowed))

    def test_only_matching_echo_frees_pending_slot(self):
        bus, dev = self.make()
        bus._configure()
        bus.send_pid(0x34)
        wire = dev.write.call_args.args[1]
        stale = bytes([(wire[0] + 1) % 10]) + wire[1:]
        other_pid = wire[:14] + b"\x24" + wire[15:]
        traffic = pack("<IIBBBB8s", 0xFFFFFFFF, 0x201, 8, 0, 0, 0, bytes(8))
        dev.read.side_effect = [stale, other_pid, traffic, TimeoutError()]
        self.assertIsNone(bus.recv())
        self.assertIsNone(bus.recv())
        self.assertEqual(bus.recv().can_id, 0x201)
        self.assertIsNone(bus.recv())
        with self.assertRaises(AckTimeout):
            bus.send_pid(0x3C)
        dev.write.assert_called_once()

    def test_timeout_even_without_another_request(self):
        bus, dev = self.make()
        bus._configure()
        with patch("rx8.gsusb_win.time.monotonic", side_effect=(3, 3.501)):
            bus.send_pid(0)
            with self.assertRaises(AckTimeout):
                bus.recv()
        with self.assertRaises(RuntimeError):
            bus.send_pid(0)
        dev.write.assert_called_once()

    def test_short_write_or_failure_stops_tx_and_resets(self):
        for outcome in (19, TimeoutError(), OSError()):
            bus, dev = self.make()
            bus._configure()
            dev.write.side_effect = [outcome]
            with self.assertRaises(OSError):
                bus.send_pid(0x3C)
            with self.assertRaises(RuntimeError):
                bus.send_pid(0x3C)
            bus.__exit__(None, None, None)
            self.assertEqual(self.modes(dev)[-1], (0, 0))
            dev.write.assert_called_once()

    def test_mixed_capture_through_bulk_endpoint(self):
        from collections import deque
        from contextlib import contextmanager
        from threading import Event
        from rx8.live import capture
        from rx8.model import TelemetryState

        bus, dev = self.make()
        rx = deque()
        stop, state = Event(), TelemetryState()
        ticks = 0
        requests = []
        recorded = []
        replies = {0: "06 41 00 00 00 08 01", 0x20: "06 41 20 00 00 10 10",
                   0x34: "06 41 34 80 00 80 00", 0x3C: "04 41 3C 1C E8",
                   0x15: "04 41 15 A0 FF"}

        def clock():
            return ticks * 0.01

        def packet(cid, data):
            return pack("<IIBBBB8s", 0xFFFFFFFF, cid, 8, 0, 0, 0, bytes.fromhex(data))

        def write(ep, wire, timeout):
            pid = wire[14]
            requests.append(pid)
            rx.extend([wire, packet(0x7E8, replies[pid])])
            return len(wire)

        def read(ep, size, timeout):
            nonlocal ticks
            ticks += 1
            if ticks >= 100:
                stop.set()
            if rx:
                return rx.popleft()
            if ticks % 5 == 1:
                return packet(0x240, "02 00 49 48 74 85 00 00")
            return packet(0x201, "21 74 00 00 3A 98 00 00")

        @contextmanager
        def open_mock(active):
            self.assertIs(active, True)
            bus._configure()
            try:
                yield bus
            finally:
                bus.__exit__(None, None, None)

        def record(f):
            recorded.append(f)
            state.apply_frame(f)

        dev.write.side_effect, dev.read.side_effect = write, read
        with patch("rx8.gsusb_win.time", SimpleNamespace(time=clock, monotonic=clock)):
            capture(True, stop, record, Mock(), transport=open_mock, clock=clock)
        self.assertEqual(requests[:2], [0, 0x20])
        self.assertEqual(set(requests), set(replies))
        self.assertEqual([f.data[2] for f in recorded if f.can_id == 0x7DF], requests)
        self.assertTrue(all(f.channel == "tx" for f in recorded if f.can_id == 0x7DF))
        snap = state.snapshot()
        self.assertEqual((snap.rpm, snap.stft_est_pct, snap.obd_cat1_c,
                          snap.obd_afr, snap.obd_o2_rear_v), (2141, -9.375, 700, 14.7, .8))
        self.assertEqual(self.modes(dev)[-1], (0, 0))


if __name__ == "__main__":
    unittest.main()
