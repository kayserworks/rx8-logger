"""Entry point for the portable Windows launcher and command files."""
import os
from pathlib import Path
import sys
import traceback

HERE = Path(__file__).resolve().parent
BASE = HERE.parent
sys.path.insert(0, str(HERE))
if sys.platform == "win32" and (BASE / "runtime/tcl").is_dir():
    for var, name in (("TCL_LIBRARY", "tcl8.6"), ("TK_LIBRARY", "tk8.6")):
        os.environ[var] = str(BASE / "runtime/tcl" / name)


def self_test():
    import unittest
    import tkinter
    import serial
    import libusb_package
    import rx8_slcan_logger_gui as gui
    from rx8.recording import iter_frames
    from rx8.model import TelemetryState
    print("Python", sys.version)
    if libusb_package.get_libusb1_backend() is None:
        raise RuntimeError("libusb DLL unavailable")
    print("pySerial, PyUSB and libusb loaded")
    suite = unittest.defaultTestLoader.discover(str(HERE / "tests"))
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        return 1
    root = tkinter.Tk()
    root.withdraw()
    app = gui.RX8App(root)
    app.open_meter_window()
    app.open_trend_window()
    app.mode = "replay"
    app.active = True
    app.paused.set()
    for frame in iter_frames(BASE / "samples/sample_30s.csv"):
        app.state.record(frame.timestamp, gui.format_slcan(frame), frame)
    app.paused_snapshot = app.state.rows[len(app.state.rows)//2]
    app.meter_window.refresh()
    app.trend_window.refresh()
    root.update()
    app.state.raw.close()
    app.state = gui.SharedState()
    app.session_obd = True
    app.source = BASE / "samples" / gui.SIMULATION
    for frame in iter_frames(app.source):
        app.state.record(frame.timestamp, gui.format_slcan(frame), frame)
    app.paused_snapshot = app.state.rows[len(app.state.rows)//2]
    if not (app.paused_snapshot.obd_cat1_c and app.paused_snapshot.obd_afr
            and app.paused_snapshot.obd_o2_rear_v is not None):
        raise RuntimeError("OBD replay self-test failed")
    app._update_summary()
    app.meter_window.dashboard.redraw()
    for name in ("OBD", "燃料補正"):
        app.trend_window.group.set(name)
        app.trend_window.switch_group()
        app.trend_window.refresh()
        root.update()
    app.state.raw.close()
    app.state = gui.SharedState()
    app.source = BASE / "samples" / gui.X1_DEMO
    for frame in iter_frames(app.source):
        app.state.record(frame.timestamp, gui.format_slcan(frame), frame)
    if len(app.state.x1_rows) != 40 or app.state.tx:
        raise RuntimeError("X1 replay self-test failed")
    app.paused_snapshot = app.state.x1_rows[-1][0]
    app._update_summary()
    app.meter_window.dashboard.redraw()
    app.trend_window.refresh()
    root.update()
    app.active = False
    app.state.raw.close()
    root.destroy()
    print("OK - Tk, replay, meter, trend, simulated CAN + OBD + X1. No CAN adapter was opened.")
    return 0


def run():
    if sys.argv[1:2] == ["--self-test"]:
        return self_test()
    if sys.argv[1:2] == ["--convert"]:
        import decode_csv
        paths = sys.argv[2:]
        if not paths:
            import tkinter as tk
            from tkinter.filedialog import askopenfilenames
            root = tk.Tk()
            root.withdraw()
            paths = askopenfilenames(title="生ログ または X1 CSVを選択（複数可）",
                                     filetypes=[("CAN CSV", "*.csv")])
            root.destroy()
            if not paths:
                return 0
        return decode_csv.main(paths)
    from rx8_slcan_logger_gui import main
    main()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except Exception:
        if sys.stderr is not None:
            traceback.print_exc()
        elif sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, traceback.format_exc()[-1500:], "RX-8 Logger", 0x10)
        raise SystemExit(2)
