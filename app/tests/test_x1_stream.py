"""Synthetic stream regression checks for passive capture, playback and export."""
import csv
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from decode_csv import aligned_frames, convert
from rx8.live import capture
from rx8.model import CanFrame, TelemetryState
from rx8.recording import iter_frames, recording_start
from rx8_slcan_logger_gui import RX8App, SharedState, format_slcan

DEMO = Path(__file__).resolve().parents[2] / "samples" / "X1_simulation_12s.csv"


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.state = SharedState()
        self.addCleanup(self.state.raw.close)
        self.speed = 1e8
        self.paused, self.stop_event = threading.Event(), threading.Event()

    def test_no_future_leak_or_duplicate(self):
        sensors = list(iter_frames(DEMO))
        data = list(aligned_frames(sensors, 0x7E8))
        self.assertEqual(len(data), 40)
        self.assertTrue(all(row.x1_complete and row.obd_age_3c_ms == 0 for row in data))
        self.assertEqual((data[0].obd_rpm, data[0].obd_speed_kph, data[0].obd_coolant_c,
                          data[0].obd_maf_g_s, data[0].obd_cat1_c), (1554, 28, 83, 10.2, 620))
        initial = list(aligned_frames(sensors, 0x420))
        self.assertIsNone(initial[0].obd_cat1_c)
        self.assertEqual(initial[1].obd_cat1_c, 620)
        self.assertFalse(any(row.x1_complete for row in initial))
        self.assertTrue(all(row.obd_afr is None and row.obd_lambda is None for row in data))

    def test_reset_error_and_independent_measurements(self):
        model = TelemetryState()
        ff, cf1, cf2 = [f for f in iter_frames(DEMO) if f.can_id == 0x7E8][:3]
        for f in (ff, cf1):
            self.assertIsNone(model.ingest(f))
        model.reset()
        self.assertIsNone(model.ingest(cf2))
        for f in (ff, cf1, replace(cf1, is_error=True), cf2):
            self.assertIsNone(model.ingest(f))
        model.ingest(ff)
        model.ingest(cf1)
        model.ingest(CanFrame(cf1.timestamp, "can0", 0x420, bytes([90]) + bytes(6)))
        s, payload = model.ingest(cf2)
        self.assertEqual(len(payload), 14)
        self.assertEqual((s.coolant_c, s.obd_coolant_c), (50, 83))
        self.assertIsNone(model.snapshot(s.timestamp + 1).obd_cat1_c)
        self.assertEqual(model.snapshot(s.timestamp + .2).obd_cat1_c, 620)
        aged = model.apply_frame(CanFrame(s.timestamp + 2.1, "can0", 0x420, bytes(7)))
        self.assertIsNone(aged.obd_maf_g_s)
        self.assertIsNone(aged.obd_cat1_c)

    def test_mock_device_only_receives(self):
        stream, stop = iter_frames(DEMO), self.stop_event

        class ReceiveOnly:
            def __init__(self, active):
                if active:
                    raise AssertionError("Active bus")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def recv(self):
                f = next(stream, None)
                if f is None:
                    stop.set()
                return f

            def send_pid(self, *args):
                raise AssertionError("Unexpected transmission")

        def record(frame):
            self.state.record(frame.timestamp, format_slcan(frame), frame, frame.channel)

        capture(False, stop, record, lambda *_: None, transport=ReceiveOnly)
        self.assertEqual((self.state.tx, self.state.obd_rx, len(self.state.x1_rows)), (0, 40, 40))
        self.assertEqual(self.state.pids, {0x3C, 0x0C, 0x0D, 0x10, 0x05})
        self.assertEqual(sum(row.x1_complete for row in self.state.history()), 40)

    @patch("rx8_slcan_logger_gui.capture", side_effect=AssertionError("USB during replay"))
    def test_gui_replay_and_x1_export(self, capture_mock):
        RX8App.replay_loop(self, DEMO)
        self.assertEqual(self.state.count, 441)
        self.assertEqual(len(self.state.x1_rows), 40)
        self.assertEqual(self.state.x1_rows[-1][0].obd_cat1_c, 716)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"再生.csv"
            self.state.save_x1(path)
            self.assertAlmostEqual(recording_start(path), recording_start(DEMO), places=5)
            original = self.state.x1_rows
            self.state = SharedState()
            self.addCleanup(self.state.raw.close)
            RX8App.replay_loop(self, path)
            self.assertTrue(self.state.summary_only)
            self.assertEqual((len(self.state.rows), self.state.tx), (40, 0))
            self.assertEqual([(s.timestamp, p) for s,p in original],
                             [(s.timestamp, p) for s,p in self.state.x1_rows])
            self.assertIsNone(self.state.rows[0].rpm)  # no ordinary CAN in a summary
            self.assertEqual(self.state.rows[0].obd_rpm, 1554)
            out = Path(tmp)/"converted.csv"
            self.assertEqual(convert(path, out), (40, 0))
            with out.open(encoding="utf-8-sig", newline="") as f:
                row = next(csv.DictReader(f))
            self.assertEqual(row["x1_complete"], "1")
            self.assertEqual(row["obd_afr"], "")
        capture_mock.assert_not_called()
