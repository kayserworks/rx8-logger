from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from rx8.recording import iter_frames, parse_slcan, recording_start


DICAN = "time_s,dir,id,ext,fd,brs,esi,rtr,len,data,raw\n"
PI = "timestamp,channel,can_id,extended,remote,dlc,data_hex"
PC = "absolute_time,relative_seconds,data"
ROW = "4.301849,Rx,081,0,0,0,0,0,4,B0 6F FF FD,\n"


class RecordingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "テスト ログ.csv"

    def write(self, text: str):
        self.path.write_text(text, encoding="utf-8-sig")

    def test_dican_origin_and_rx_only(self):
        self.write(
            "# diCAN 1.3.0.0 recording export\n# bitrate: 500000 nominal, classic CAN\n"
            "# started: 2020-01-02T03:04:05.1234567Z (local offset +09:00)\n"
            + DICAN + ROW.replace("Rx", "Tx") + ROW + ROW.replace("4.301849", "4.300000")
        )
        t = datetime(2020, 1, 2, 3, 4, 5, 123456, tzinfo=timezone.utc).timestamp()
        self.assertEqual(recording_start(self.path), t)
        first, second = iter_frames(self.path)
        self.assertAlmostEqual(first.timestamp, t+4.301849, places=6)
        self.assertLess(second.timestamp, first.timestamp)
        self.assertEqual(first.channel, "can0")
        self.assertEqual(first.can_id, 0x081)
        self.assertEqual(first.data, bytes.fromhex("B0 6F FF FD"))

    def test_no_start_and_streaming(self):
        self.write(DICAN + ROW + "broken\n")
        self.assertEqual(recording_start(self.path), 0)
        frames = iter_frames(self.path)
        self.assertEqual(next(frames).timestamp, 4.301849)
        with self.assertRaisesRegex(ValueError, "3行目"):
            next(frames)

    def test_pi_old_and_new_flags(self):
        self.write(PI + "\n32.01,can1,0x201,0,0,2,aabb\n")
        self.assertEqual(recording_start(self.path), 32.01)
        frame, = iter_frames(self.path)
        self.assertEqual(frame.can_id, 0x201)
        self.assertEqual(frame.channel, "can1")
        self.assertFalse(frame.is_fd)
        self.write(PI + ",fd,error\n42.01,can0,0x801,1,0,2,aabb,1,0\n42.02,can0,0xA,0,0,0,,0,1\n")
        fd, err = iter_frames(self.path)
        self.assertTrue(fd.is_extended and fd.is_fd)
        self.assertFalse(fd.is_error)
        self.assertTrue(err.is_error)

    def test_pc_raw(self):
        ts = "2020-01-02 12:34:56.027"
        self.write(PC + f"\n{ts},0.1,V1234\n{ts},0.1,t2012ABCD\n")
        self.assertEqual(recording_start(self.path), datetime.fromisoformat(ts).timestamp())
        frame, = iter_frames(self.path)
        self.assertEqual(frame.channel, "can0")
        self.assertEqual(frame.data, b"\xab\xcd")
        self.write(PC + f",channel\n{ts},0.1,t2012ABCD,can1\n")
        frame, = iter_frames(self.path)
        self.assertEqual(frame.channel, "can1")

    def test_remote_and_stamp(self):
        self.assertTrue(parse_slcan("R000002018", 5).is_remote)
        self.assertEqual(parse_slcan("t0814Aabbccdd002A", 6).data, bytes.fromhex("aabbccdd"))
        with self.assertRaises(ValueError):
            parse_slcan("t0814AB", 2)

    def test_invalid_files(self):
        for content, msg in (
            ("# bitrate: 125000 nominal\n"+DICAN+ROW, "500000"),
            (DICAN+ROW.replace("Rx", "Tx"), "受信フレーム"),
            (DICAN+ROW.replace("4.301849", "nan"), "時刻"),
            (DICAN+ROW.replace("081", "FFF"), "CAN ID"),
            (DICAN+ROW.replace(",4,", ",8,"), "データ長"),
            (DICAN+ROW.replace("B0", "BBGG"), "2行目"),
            ("timestamp,rpm\n123.4,1500\n", "生ログ"),
            ("", "ヘッダ"),
        ):
            with self.subTest(msg=msg):
                self.write(content)
                with self.assertRaisesRegex(ValueError, msg):
                    list(iter_frames(self.path))
        self.path.write_bytes(DICAN.encode("utf-8") + b"\xff")
        with self.assertRaisesRegex(ValueError, "2行目: UTF-8"):
            list(iter_frames(self.path))


if __name__ == "__main__":
    unittest.main()
