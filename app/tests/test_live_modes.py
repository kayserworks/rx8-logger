"""USB-free mode/recording tests for the Windows build."""
import csv
import tempfile
import unittest
from pathlib import Path
from threading import Event

from rx8.live import capture
from rx8.model import CanFrame
from rx8.recording import iter_frames
from rx8.gsusb_win import READ_PIDS
from rx8.obd import POLL_PIDS
from rx8_slcan_logger_gui import SharedState, format_slcan, SIMULATION
from decode_csv import convert


class Stream:
    def __init__(self, failure=""):
        self.stop = Event()
        self.ts = 0
        self.logs = []
        self.requests = []
        self.states = []
        self.opened = []
        self.closed = []
        self.failure = failure

    def __call__(self, active):
        self.active = active
        self.opened.append(active)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed.append(self.active)

    def recv(self):
        self.ts += 1
        if self.ts == 200:
            self.stop.set()
        if self.failure == "other" and self.ts == 1:
            return CanFrame(self.now(), "can0", 0x7DF, bytes.fromhex("02010C0000000000"))
        if self.failure == "error" and self.ts == 1:
            return CanFrame(self.now(), "can0", 0, bytes(8), is_error=True)
        if self.failure == "echo" and self.requests and self.active:
            raise TimeoutError("no echo")
        if self.failure == "stop" and self.ts == 2:
            self.stop.set()
        if self.failure == "idle":
            return None
        if self.ts % 2 and self.failure != "no_pcm":
            return CanFrame(self.now(), "can0", 0x201, bytes.fromhex("217400003A980000"))
        return CanFrame(self.now(), "can0", 0x240, bytes.fromhex("0200494874850000"))

    def send_pid(self, pid):
        assert self.active and not self.stop.is_set()
        self.requests.append(pid)
        if self.failure == "write":
            raise OSError("not written")
        return CanFrame(self.now(), "tx", 0x7DF, bytes([2, 1, pid, 0, 0, 0, 0, 0]))

    def now(self):
        return self.ts / 100

    def run(self, active=True):
        capture(active, self.stop, self.logs.append,
                lambda *parts: self.states.append(parts), transport=self, clock=self.now)


class LiveModeTests(unittest.TestCase):
    def test_no_writes_in_listen_only(self):
        self.assertEqual(POLL_PIDS, READ_PIDS)
        d = Stream()
        d.run(False)
        self.assertEqual(d.requests, [])
        self.assertEqual(d.closed, [False])
        self.assertEqual(len(d.logs), 200)

    def test_no_request_if_silent_or_incomplete_or_stopped(self):
        for issue in ("idle", "no_pcm", "stop"):
            with self.subTest(issue=issue):
                d = Stream(issue)
                d.run()
                self.assertEqual(d.requests, [])
                self.assertEqual(d.closed, [True])

    def test_no_answer_drops_to_listen_only_and_still_records(self):
        d = Stream()
        d.run()
        self.assertEqual(d.requests, [0, 0])
        self.assertEqual(d.opened, [True, False])
        self.assertEqual(d.closed, d.opened)
        self.assertIn("応答なし", d.states[-1][1])
        self.assertEqual(d.logs[-1].timestamp, 2)
        self.assertEqual(len(d.logs), 202)

    def test_detect_tester_can_error_and_usb_failures(self):
        for issue in ("other", "error", "echo", "write"):
            with self.subTest(issue=issue):
                d = Stream(issue)
                d.run()
                self.assertEqual(d.requests, [] if issue in ("other", "error") else [0])
                self.assertEqual(d.opened, [True, False])
                self.assertEqual(d.closed, d.opened)
                self.assertIn("OBD停止", d.states[-1][1])
                self.assertEqual(d.logs[-1].timestamp, 2)

    def test_record_replay_and_export(self):
        shared = SharedState()
        self.addCleanup(shared.raw.close)
        for f in iter_frames(Path(__file__).resolve().parents[2] / "samples" / SIMULATION):
            shared.record(f.timestamp, format_slcan(f), f, f.channel)
        self.assertEqual((shared.count, shared.tx, shared.obd_rx), (1200, 200, 200))
        with tempfile.TemporaryDirectory() as out:
            raw, live, offline = (Path(out)/name for name in ("r.csv", "l.csv", "o.csv"))
            shared.save_raw(raw)
            shared.save_decoded(live)
            self.assertEqual(sum(f.channel=="tx" for f in iter_frames(raw)), 200)
            self.assertEqual(convert(raw, offline)[0], 200)
            for dest in (live, offline):
                with dest.open(encoding="utf-8-sig", newline="") as fp:
                    rows = list(csv.DictReader(fp))
                self.assertEqual(rows[0]["obd_afr"], "")
                self.assertTrue(all(row["obd_cat2_c"] == "" for row in rows))
                self.assertTrue(all(row["obd_o2_front_v"] == "" for row in rows))
                for col in ("obd_cat1_c","obd_afr","obd_lambda","obd_target_lambda",
                            "obd_o2_front_ma","obd_o2_rear_v","obd_age_34_ms",
                            "stft_est_pct","obd_stft_pct","rpm","speed_kph"):
                    self.assertTrue(rows[-1][col], col)
                self.assertAlmostEqual(float(rows[-1]["obd_afr"]), 14.7*float(rows[-1]["obd_lambda"]))


if __name__ == "__main__":
    unittest.main()
