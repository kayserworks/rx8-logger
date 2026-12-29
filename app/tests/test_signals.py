import csv
import tempfile
import unittest
from pathlib import Path
from struct import pack, unpack
from unittest.mock import Mock, patch

from rx8.model import (CanFrame, TelemetryState, DistanceCounter, estimate_gear, GEAR_CENTERS,
                       SNAPSHOT_FIELDS, snapshot_row, valid_frame)
from rx8.gsusb_win import GsUsbListener, _parse_packet
from rx8.recording import iter_frames
from decode_csv import aligned_frames, convert

SAMPLE = Path(__file__).resolve().parents[2] / "samples/sample_30s.csv"


def frame(t, i, b):
    return CanFrame(t, "can0", i, bytes.fromhex(b))


class DecodeTests(unittest.TestCase):
    def setUp(self):
        self.m = TelemetryState()

    def read(self, i, payload, t=1.0):
        return self.m.apply_frame(frame(t, i, payload))

    def test_driving(self):
        self.read(0x231, "FF 00 FF FF 00")
        s = self.read(0x201, "21 74 00 00 3A 98 00 00", 1.018)
        self.assertEqual((s.rpm, s.speed_kph, s.gear), (2141, 50.0, "4"))
        self.assertEqual(self.read(0x231, "0F 00 FF FF 00", 1.019).gear, "--")
        self.assertEqual(self.read(0x231, "FF 00 FF FF 00", 1.041).gear, "--")

    def test_gears(self):
        for n, ref in enumerate(GEAR_CENTERS, 1):
            self.assertEqual(estimate_gear(20*ref, 20, 255, -0.020), str(n))
            self.assertEqual(estimate_gear(20*ref*1.021, 20, 255, 0), "--")
        self.assertEqual(estimate_gear(15*ref, 15, 255, 0), "--")

    def test_speed_current_without_wheel_override(self):
        self.assertEqual(self.read(0x201, "0000000027100000").speed_kph, 0)
        self.assertEqual(self.read(0x201, "000000003AC00000").speed_kph, 50.4)
        x = self.read(0x4B0, "2710277427D8283C")
        y = self.read(0x4B1, "0000006400C8012C")
        self.assertEqual([x.wheel_b0_kph, x.wheel_b2_kph, x.wheel_b4_kph, x.wheel_b6_kph],
                         [0, 1, 2, 3])
        self.assertEqual(y.wheel_4b1_b6_kph, 3)
        self.assertEqual(y.speed_kph, 50.4)
        for word in ("0000","FFFF"):
            s = self.read(0x201, "00000000" + word + "C800")
            self.assertEqual((s.rpm, s.speed_kph, s.b6_201_raw), (0, None, 200))

    def test_temps(self):
        self.read(0x420, "8C000000004000")
        self.read(0x240, "0000008C00000000")
        s = self.read(0x250, "0000005201D02400")
        self.assertEqual((s.coolant_c,s.coolant_240_c,s.iat_est_c,s.u45_250_raw,s.b6_250_raw),
                         (100,100,42,464,36))
        self.assertIsNone(self.read(0x240, "00"*8).coolant_240_c)
        self.assertIsNone(self.read(0x250, "00"*8).iat_est_c)
        self.assertNotIn("oil_temp_c", SNAPSHOT_FIELDS)
        self.assertNotIn("oil_pressure_raw", SNAPSHOT_FIELDS)

    def test_brakes_and_signed_angle(self):
        self.read(0x212, "FEFEFE34404800")
        self.read(0x203, "00000000AF0200")
        s = self.read(0x081, "B06FFFFD")
        self.assertEqual((s.brake, s.brake_203, s.park_est, s.steering_raw), (True, True, True, -3))
        self.assertFalse(self.read(0x212, "FEFEFE34004000").brake)
        self.assertFalse(self.read(0x203, "00000000AF0300").brake_203)
        self.assertEqual(self.read(0x215, "0000000000000900").b6_215_raw, 9)
        self.assertEqual(self.read(0x430, "A0000000000000").b0_430_raw, 160)

    def test_counter(self):
        d = DistanceCounter()
        self.assertIsNone(d.feed(0, 254))
        self.assertEqual(d.feed(0.1, 1), 0.392)
        self.assertIsNone(d.feed(0.2, 0))
        self.assertIsNone(d.feed(0.3, 45))
        self.assertIsNone(d.feed(20, 50))
        self.assertEqual(d.feed(20.1, 52), 1.176)
        self.read(0x420, "8C010000004000")
        self.read(0x4C0, "01")
        self.read(0x420, "8C020000004000", 1.1)
        s = self.read(0x4C0, "03", 1.1)
        self.assertEqual((s.trip_est_m,s.trip_4c0_est_m), (0.392, 0.784))
        self.m.reset()
        self.assertIsNone(self.read(0x4C0, "04", 1.2).trip_4c0_est_m)

    def test_invalid_stale(self):
        for extra in ("is_extended","is_remote","is_fd","is_error"):
            self.assertFalse(valid_frame(CanFrame(1,"can0",0x201,bytes(8), **{extra:True})))
        self.assertFalse(valid_frame(CanFrame(1,"can1",0x201,bytes(8))))
        self.assertFalse(valid_frame(CanFrame(1,"can0",0x201,bytes(7))))
        self.read(0x201,"0000000027100000")
        self.assertIsNone(self.read(0x081, "B06FFFFD", 1.3).rpm)
        with patch("rx8.model.time.monotonic", return_value=1e12):
            self.assertIsNone(self.m.snapshot().steering_raw)

    def test_alignment(self):
        frames = [frame(1.341244, 0x231, "FF00FFFF00"), frame(1.352909,0x420,"7B1B0000010000"),
                  frame(1.371578,0x201,"210FFFFF3A560EFF"),frame(1.372421,0x231,"FF00FFFF00"),
                  frame(22,0x420,"7B1B0000010000")]
        a,b = aligned_frames(frames)
        self.assertEqual(a.gear, "4")
        self.assertEqual((b.gear,b.rpm,b.trip_est_m), ("--",None,None))
        self.assertEqual(dict(zip(SNAPSHOT_FIELDS,snapshot_row(b)))["gear"], "")

    def test_sample(self):
        with tempfile.TemporaryDirectory() as folder:
            dst = Path(folder) / "output.csv"
            count, gears = convert(SAMPLE, dst)
            self.assertEqual(count, 300)
            self.assertGreater(gears, 0)
            with dst.open(encoding="utf-8-sig") as fp:
                rows = list(csv.DictReader(fp))
            self.assertEqual({r["gear"] for r in rows}, {"", "2","3","4"})
            self.assertEqual({r["brake"] for r in rows}, {"0","1"})
            with self.assertRaises(FileExistsError):
                convert(SAMPLE, dst)


class TransportTests(unittest.TestCase):
    def device(self, product="SH-C31x", flags=1):
        obj = GsUsbListener()
        obj.device = Mock(product=product, bcdDevice=0x0217)
        obj.device.ctrl_transfer.side_effect = lambda rt,req,value,i,b,timeout: (
            pack("<10I",flags,170000000,1,256,1,128,128,1,512,1)
            if req == 4 else len(b))
        obj.usb = Mock()
        return obj

    def test_only_listen(self):
        d = self.device()
        dev = d.device
        d._configure()
        d.__exit__(None,None,None)
        dev.write.assert_not_called()
        calls = [c.args for c in dev.ctrl_transfer.call_args_list]
        self.assertEqual([unpack("<II",c[4]) for c in calls if c[1]==2], [(0,0),(1,1),(0,0)])
        prop,p1,p2,sjw,brp=unpack("<5I",next(c[4] for c in calls if c[1]==1))
        self.assertEqual((prop+p1+p2+1)*brp*500000,170000000)
        d.usb.util.dispose_resources.assert_called_once_with(dev)

    def test_reject(self):
        for dev in [self.device("canable2 gs_usb"),self.device(flags=0)]:
            with self.assertRaises(RuntimeError):
                dev._configure()
            self.assertFalse(dev._started)

    def test_packet(self):
        raw = pack("<IIBBBB8s",0xffffffff,0x201,8,0,0,0,bytes.fromhex("217400003A980000"))
        self.assertEqual(_parse_packet(raw,12).can_id, 0x201)
        self.assertIsNone(_parse_packet(bytes(4)+raw[4:],12))
        with self.assertRaises(ValueError):
            _parse_packet(raw[:5],12)
        with self.assertRaises(RuntimeError):
            _parse_packet(raw[:10]+b"\x01"+raw[11:],12)


if __name__ == "__main__":
    unittest.main()
