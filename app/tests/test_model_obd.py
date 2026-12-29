"""Passive mixed-stream regression tests. All CAN/OBD frames here are synthetic."""
import csv
from pathlib import Path
import tempfile
import unittest

from decode_csv import aligned_frames, convert
from rx8.model import (CanFrame, SNAPSHOT_FIELDS, TelemetryState, snapshot_row,
                       valid_frame)
from rx8.obd import OBD_KEYS, OBD_TTL


def can(ts, payload="8B 33 00 00 01 00 00", ident=0x420, channel="can0"):
    return CanFrame(ts, channel, ident, bytes.fromhex(payload))


def pcm(ts, payload):
    return can(ts, payload, 0x7E8)


CAT1 = "04 41 3C 1C E8 00 00 00"  # 700 C
CAT2 = "04 41 3E 28 A0 00 00 00"  # 1000 C
WIDE = "06 41 34 80 00 80 00 00"
REAR = "04 41 15 A0 FF 00 00 00"
FUEL = "02 00 49 48 74 85 00 00"


class MixedTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.live = TelemetryState()

    def test_can_only_with_empty_initialization(self):
        s = self.live.apply_frame(can(1.0, FUEL, 0x240))
        self.assertEqual((s.fuel_status_est, s.coolant_240_c), (2, 32))
        self.assertAlmostEqual(s.load_est_pct, 73 * 100 / 255)
        self.assertEqual((s.stft_est_pct, s.ltft_est_pct), (-9.375, 3.90625))
        self.assertTrue(all(getattr(s, key) is None for key in OBD_KEYS))
        s = self.live.apply_frame(can(1.1, "00" * 8, 0x240))
        for key in ("coolant_240_c", "fuel_status_est", "load_est_pct",
                    "stft_est_pct", "ltft_est_pct"):
            self.assertIsNone(getattr(s, key))

    def test_independent_sources_and_ages(self):
        t = 1777777777.0
        for f in (pcm(t, CAT1), pcm(t+.01, CAT2), pcm(t+.02, REAR), pcm(t+.03, WIDE),
                  pcm(t+.04, "03 41 06 83 00 00 00 00"), can(t+.05, FUEL, 0x240)):
            self.live.apply_frame(f)
        s = self.live.apply_frame(can(t+.1))
        self.assertEqual((s.obd_cat1_c, s.obd_cat2_c, s.obd_o2_rear_v), (700, 1000, .8))
        self.assertEqual((s.obd_lambda, s.obd_afr, s.obd_o2_front_ma), (1, 14.7, 0))
        self.assertEqual((s.obd_age_3c_ms, s.obd_age_3e_ms, s.obd_age_15_ms,
                          s.obd_age_34_ms, s.obd_age_06_ms), (100, 90, 80, 70, 60))
        self.assertEqual((s.stft_est_pct, s.obd_stft_pct), (-9.375, 2.34375))
        s = self.live.apply_frame(can(t + OBD_TTL + .015))
        self.assertIsNone(s.obd_age_3c_ms)
        self.assertIsNone(s.obd_cat2_c)
        self.assertEqual(s.obd_lambda, 1)
        self.assertIsNone(s.stft_est_pct)
        self.live.reset()
        s = self.live.apply_frame(can(t + OBD_TTL + .016))
        self.assertIsNone(s.obd_lambda)

    def test_exclude_other_channels_ids_requests_and_negative_replies(self):
        for f in (can(1., CAT1, 0x7E8, "can1"), can(1., CAT1, 0x7E9),
                  can(1., "02 01 3C 00 00 00 00 00", 0x7DF, "tx"),
                  pcm(1., "03 7F 01 12 00 00 00 00"),
                  pcm(1., "06 41 00 FF FF FF FF 00")):
            self.assertFalse(valid_frame(f))
            self.assertTrue(all(getattr(self.live.apply_frame(f), k) is None for k in OBD_KEYS))

    def test_no_future_values_and_latest_shared_field(self):
        a, b, c, d = aligned_frames([
            can(1.), pcm(1.01, CAT1), pcm(1.02, WIDE), can(1.1),
            pcm(1.101, CAT2), pcm(1.102, "06 41 24 60 00 40 00 00"),
            can(1.2), can(1.3+OBD_TTL)])
        self.assertIsNone(a.obd_cat1_c)
        self.assertEqual((b.obd_cat1_c, b.obd_age_3c_ms, b.obd_lambda), (700, 90, 1))
        self.assertIsNone(b.obd_cat2_c)
        self.assertEqual((c.obd_cat1_c, c.obd_cat2_c, c.obd_age_3e_ms), (700, 1000, 99))
        self.assertEqual((c.obd_lambda, c.obd_age_24_ms, c.obd_age_34_ms), (.75, 98, 180))
        row = dict(zip(SNAPSHOT_FIELDS, snapshot_row(d)))
        for k in OBD_KEYS:
            self.assertEqual(row[k], "")
        self.assertEqual(row["obd_age_24_ms"], "")

    def test_clock_rollback(self):
        self.live.apply_frame(pcm(1.3, WIDE))
        self.assertIsNone(self.live.apply_frame(can(1.29)).obd_lambda)
        self.live.apply_frame(can(.5))
        self.assertIsNone(self.live.apply_frame(can(1.4)).obd_lambda)

    def test_csv_roundtrip_both_anchors(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "raw.csv"
            path.write_text(
                "absolute_time,relative_seconds,data,channel\n"
                "2020-01-02 12:34:00.000,0,t7DF802013C0000000000,tx\n"
                "2020-01-02 12:34:00.020,.02,t7E8804413C1CE8000000,can0\n"
                "2020-01-02 12:34:00.040,.04,t24080200494874850000,can0\n"
                "2020-01-02 12:34:00.045,.045,t2018217400003A980000,can0\n"
                "2020-01-02 12:34:00.050,.05,t42078B330000010000,can0\n"
                "2020-01-02 12:34:00.051,.051,t7E880641348000800000,can0\n",
                encoding="utf-8-sig")
            for anchor, age in ((0x420, 30), (0x201, 25)):
                out = path.with_name(f"{anchor}.csv")
                count, _ = convert(path, out, anchor)
                self.assertEqual(count, 1)
                with out.open(encoding="utf-8-sig", newline="") as f:
                    row, = csv.DictReader(f)
                self.assertEqual(float(row["obd_cat1_c"]), 700)
                self.assertEqual(float(row["obd_age_3c_ms"]), age)
                self.assertEqual(float(row["rpm"]), 2141)
                self.assertEqual(float(row["stft_est_pct"]), -9.375)
                self.assertEqual(row["obd_afr"], "")


if __name__ == "__main__":
    unittest.main()
