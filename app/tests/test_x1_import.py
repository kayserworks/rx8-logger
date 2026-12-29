"""Synthetic X1 summary and PC error import checks, independent of hardware."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from rx8.recording import X1_HEADER, iter_frames, recording_start
from rx8.x1 import X1Decoder

HEADER = (
    "ログファイル,受信完了日時_PC,ログ内経過_s,1本目開始から_s,"
    "触媒温度_B1S1_℃,冷却水温_℃,回転数_rpm,車速_km_h,吸入空気量_g_s,"
    "PID3C_上位下位_HEX,7E8_結合後14バイト_HEX\n"
)
DATA = "41 0C 0E 10 0D 00 05 74 10 02 26 3C 1C E9"
SAMPLE = f"one.csv,2020-01-02 12:00:01.125,1.125,1.125,700.1,76,900,0,5.50,1C E9,{DATA}\n"


class X1ImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "合成.csv"

    def test_complete_samples_preserve_gap_and_origin(self):
        self.assertEqual(",".join(X1_HEADER) + "\n", HEADER)
        second = SAMPLE.replace("one", "two").replace("01.125,1.125,1.125", "42.125,0.1,42.125")
        self.path.write_text(HEADER + SAMPLE + "\n" + second, encoding="utf-8-sig")
        start = datetime(2020, 1, 2, 12).timestamp()
        self.assertEqual(recording_start(self.path), start)
        first, last = iter_frames(self.path)
        self.assertEqual(first.timestamp, start + 1.125)
        self.assertEqual(last.timestamp, start + 42.125)
        for sample in (first, last):
            self.assertTrue(sample.is_x1_summary)
            self.assertEqual((sample.channel, sample.can_id, sample.data), ("can0", 0x7E8, bytes.fromhex(DATA)))

    def test_bad_summary_reports_offending_row(self):
        for old, bad in (
            ("700.1", "700.0"), (",76,", ",75,"), ("900", "901"),
            (",0,", ",1,"), ("5.50", "nan"), (DATA, DATA[:-3]), ("3C", "3E"),
            (",1.125,1.125,", ",1.125,2.0,"), (",1.125,1.125,", ",1.125,nan,"),
        ):
            with self.subTest(old=old, bad=bad):
                self.path.write_text(HEADER + SAMPLE + SAMPLE.replace(old, bad), encoding="utf-8")
                samples = iter_frames(self.path)
                next(samples)
                with self.assertRaisesRegex(ValueError, "3行目"):
                    next(samples)

    def test_raw_error_breaks_partial_response(self):
        self.path.write_text(
            "absolute_time,relative_seconds,data,channel\n"
            "2020-01-02 12:00:00.000,0,t7E88100E410C0E100D00,can0\n"
            "2020-01-02 12:00:00.001,0.001,#ERROR 8 0102030405060708,can0\n"
            "2020-01-02 12:00:00.002,0.002,t7E882105741002263C1C,can0\n"
            "2020-01-02 12:00:00.003,0.003,t7E8222E9,can0\n",
            encoding="utf-8",
        )
        ff, error, cf1, cf2 = iter_frames(self.path)
        self.assertTrue(error.is_error)
        self.assertFalse(error.is_x1_summary)
        self.assertEqual((error.can_id, error.data), (8, bytes(range(1, 9))))
        decoder = X1Decoder()
        for frame in (ff, error, cf1, cf2):
            self.assertIsNone(decoder.feed(frame))
        for frame in (ff, cf1):
            self.assertIsNone(decoder.feed(frame))
        self.assertEqual(decoder.feed(cf2)[0x3C]["obd_cat1_c"], 700.1)


if __name__ == "__main__":
    unittest.main()
