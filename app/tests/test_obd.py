"""Offline vectors and simulated monotonic scheduling; never opens USB."""
import unittest
from dataclasses import replace

from rx8.model import CanFrame
from rx8.obd import OBD_KEYS, POLL_PIDS, OBD_TTL, Poller, parse_obd


def frame(text):
    return CanFrame(1760000000., "can0", 0x7E8, bytes.fromhex(text))


def page(base, *pids):
    mask = sum(1 << (base + 32 - pid) for pid in pids)
    return frame(f"06 41 {base:02X} {mask:08X} 00")


def answer(pid):
    size = {4: 1, 6: 1, 7: 1, 0x24: 4, 0x34: 4}.get(pid, 2)
    return frame(f"{size + 2:02X} 41 {pid:02X}" + " 80" * size)


class ParseTests(unittest.TestCase):
    def test_vectors(self):
        pairs = [
            ("04 41 03 02 00", 3, {"obd_fuel_status": 2}),
            ("03 41 04 FF", 4, {"obd_load_pct": 100}),
            ("03 41 06 75", 6, {"obd_stft_pct": -8.59375}),
            ("04 41 07 85 FF", 7, {"obd_ltft_pct": 3.90625}),
            ("04 41 14 14 FF", 0x14, {"obd_o2_front_v": 0.1}),
            ("04 41 15 A0 FF", 0x15, {"obd_o2_rear_v": 0.8}),
            ("06 41 24 60 00 40 00", 0x24,
             {"obd_lambda": 0.75, "obd_afr": 0.75 * 14.7, "obd_o2_front_v": 2}),
            ("06 41 34 80 00 80 00", 0x34,
             {"obd_lambda": 1., "obd_afr": 14.7, "obd_o2_front_ma": 0}),
            ("06 41 34 70 00 7E 80", 0x34,
             {"obd_lambda": 0.875, "obd_afr": 0.875 * 14.7, "obd_o2_front_ma": -1.5}),
            ("04 41 3C 1C E8", 0x3C, {"obd_cat1_c": 700}),
            ("04 41 3E 28 A3", 0x3E, {"obd_cat2_c": 1000.3}),
            ("04 41 44 78 00", 0x44, {"obd_target_lambda": 0.9375}),
        ]
        self.assertEqual(set(OBD_KEYS), set().union(*(set(x[2]) for x in pairs)))
        for raw, pid, expected in pairs:
            with self.subTest(pid=pid):
                self.assertEqual(parse_obd(frame(raw)), (pid, expected))
                padded = frame(raw + " AA" * (8 - len(bytes.fromhex(raw))))
                self.assertEqual(parse_obd(padded), (pid, expected))
        for p in (0, 0x20, 0x40):
            self.assertEqual(parse_obd(page(p, p+1)), (p, {}))

    def test_reject_bad_frames(self):
        for text in ("", "00", "03 41 04", "03 41 34 80 00 00 00 00",
                     "06 41 24 80 00", "04 41 15 A0", "06 41 20 FF FF FF",
                     "02 01 34 00 00 00 00 00", "03 7F 01 11", "04 62 15 A0 FF",
                     "10 06 41 34 80 00 80 00", "21 41 3C 1C E8", "04 41 00 00 00",
                     "06 41 34 80 00 80 00 00 00", "04 41 FF 00 00",
                     "06 41 3C 1C E8 1C E8 00", "04 41 04 80 FF"):
            with self.subTest(text=text):
                self.assertIsNone(parse_obd(frame(text)))
        base = answer(0x34)
        for arg in ({"channel": "tx"}, {"can_id": 0x7E9}, {"can_id": 0x7DF},
                    {"is_extended": True}, {"is_fd": True}, {"is_error": True},
                    {"is_remote": True}, {"timestamp": float("nan")}):
            self.assertIsNone(parse_obd(replace(base, **arg)))


class PollTests(unittest.TestCase):
    def setUp(self):
        self.p = Poller()

    def discover(self, *pages):
        for n, response in enumerate(pages):
            ts = n * 0.12
            self.assertFalse(self.p.stopped)
            self.assertEqual(self.p.due(ts), n * 32)
            self.p.feed(response, ts + 0.01)

    def test_supported_only_and_rates(self):
        self.discover(page(0, 3, 4, 6, 7, 0x14, 0x15, 0x20),
                      page(0x20, 0x24, 0x34, 0x3C, 0x3E, 0x40), page(0x40, 0x44, 0x60))
        last = {}
        previous = 0.24
        for tick in range(30, 2030):
            ts = tick / 100.
            pid = self.p.due(ts)
            if pid is None:
                continue
            self.assertIn(pid, POLL_PIDS)
            self.assertGreaterEqual(ts - previous, 0.1 - 1e-9)
            self.assertLess(ts - last.get(pid, 0), OBD_TTL)
            last[pid] = previous = ts
            self.p.feed(answer(pid), ts + 0.001)
        self.assertEqual(set(last), {3, 4, 6, 7, 0x34, 0x15, 0x3C, 0x3E, 0x44})
        self.assertIn("34", self.p.summary())
        self.assertNotIn("24", self.p.summary())
        self.assertIn("24", self.p.details())

    def test_no_matching_reply(self):
        self.assertEqual(self.p.due(0), 0)
        for bad in (page(0x20, 0x3C), answer(3), replace(page(0, 4), can_id=0x7E9),
                    replace(page(0, 4), channel="can1"), frame("03 7F 02 11")):
            self.p.feed(bad, 0.01)
        self.assertIsNone(self.p.due(0.2))
        self.p.feed(page(0, 0x15), 0.45)  # Late response does not count.
        self.assertIsNone(self.p.due(0.5))
        self.assertEqual(self.p.due(1.1), 0)
        self.assertIsNone(self.p.due(1.5))
        self.assertTrue(self.p.stopped)
        self.assertIn("応答なし", self.p.summary())
        self.assertIsNone(self.p.due(3000))

    def test_empty_subset(self):
        self.discover(page(0, 0x01, 0x02, 0x0C))
        self.assertTrue(self.p.stopped)
        self.assertIsNone(self.p.due(12))

    def test_partial_pages_keep_supported_pids(self):
        self.discover(page(0, 0x15, 0x20))
        self.assertEqual(self.p.due(.11), 0x20)
        self.p.feed(frame("03 7F 01 31"), .12)
        self.assertEqual(self.p.due(.22), 0x15)
        self.assertIn("20 拒否 31", self.p.details())
        self.assertIn("未確認　24 34 3C 3E 44", self.p.details())

    def test_switch_to_supported_alternatives(self):
        self.discover(page(0, 0x14, 0x20), page(0x20, 0x24, 0x34))
        self.assertEqual(self.p.due(.30), 0x34)
        self.p.feed(frame("03 7F 01 31"), .31)
        self.assertIsNone(self.p.due(.32))
        self.assertEqual(self.p.due(.45), 0x24)
        self.p.feed(frame("03 7F 01 31"), .47)
        self.assertEqual(self.p.due(.56), 0x14)
        self.p.feed(answer(0x14), .58)
        self.assertFalse(self.p.stopped)
        self.assertIn("除外 24 34", self.p.summary())

    def test_timeout_removes_only_failed_pid(self):
        self.discover(page(0, 4, 0x15))
        requests = []
        for tick in range(11, 500, 2):
            now = tick / 100
            pid = self.p.due(now)
            if pid is not None:
                requests.append(pid)
                if pid == 4:
                    self.p.feed(answer(pid), now + .01)
        self.assertEqual(requests.count(0x15), 2)
        self.assertGreater(requests.count(4), 3)
        self.assertIn("15 応答なし", self.p.details())
        self.assertFalse(self.p.stopped)

    def test_no_data_and_nrc(self):
        self.discover(page(0, 0x15))
        self.assertEqual(self.p.due(.11), 0x15)
        self.assertIsNone(self.p.due(.5))
        self.assertEqual(self.p.due(1.1), 0x15)
        self.assertIsNone(self.p.due(1.5))
        self.assertTrue(self.p.stopped)
        self.assertIsNone(self.p.due(500))
        self.p = Poller()
        self.assertEqual(self.p.due(11), 0)
        self.p.feed(frame("03 7F 01 11"), 11.01)
        self.assertTrue(self.p.stopped)
        self.assertIn("非対応", self.p.summary())
        self.assertIsNone(self.p.due(18))

    def test_busy_and_pending(self):
        self.assertEqual(self.p.due(0), 0)
        self.p.feed(frame("03 7F 01 21"), .012)
        self.assertIsNone(self.p.due(.4))
        self.assertEqual(self.p.due(.6), 0)
        self.p.feed(frame("03 7F 01 78"), .65)
        self.assertIsNone(self.p.due(3))
        self.p.feed(frame("03 7F 01 78"), 4)
        self.assertIsNone(self.p.due(5.7))
        self.assertTrue(self.p.stopped)


if __name__ == "__main__":
    unittest.main()
