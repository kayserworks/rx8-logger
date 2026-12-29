"""Offline conversion of diCAN or RX-8 raw recordings. No USB or GUI required."""
from __future__ import annotations

import argparse
import csv
from collections import deque
from pathlib import Path
import sys
import tempfile

from rx8.model import Decoder, SNAPSHOT_FIELDS, compose, snapshot_row, valid_frame, EPS, PCM_REPLY
from rx8.recording import iter_frames, recording_start


def aligned_frames(frames, anchor=0x420):
    """Nearest CAN samples + independently aged OBD replies at the anchor time."""
    decoder = Decoder()
    windows = {}
    pending = deque()
    last = None

    def sample(stamp, own, obd):
        keep = {anchor: (stamp, own)}
        for cid, entries in windows.items():
            if cid == anchor:
                continue
            tolerance = 0.050 if cid in (0x240, 0x250, 0x420, 0x4C0) else 0.020
            while entries and stamp - entries[0][0] > tolerance + EPS:
                entries.popleft()
            if not entries:
                continue
            closest = min(entries, key=lambda e: round(abs(stamp - e[0]), 6))
            if abs(stamp - closest[0]) <= tolerance + EPS:
                keep[cid] = closest
        # The two closest frames on opposite sides of 0x420 can be
        # >20 ms apart. In that case try a closer 231 for the current 201.
        if 0x201 in keep and 0x231 in keep:
            rev_time = keep[0x201][0]
            if abs(rev_time - keep[0x231][0]) > 0.020 + EPS:
                eligible = (e for e in windows[0x231] if abs(e[0] - stamp) <= 0.020 + EPS)
                keep[0x231] = min(eligible, key=lambda e: abs(e[0] - rev_time))
        return compose(stamp, keep, obd)

    for frame in frames:
        if not valid_frame(frame):
            continue
        ts = frame.timestamp
        if last is not None and (ts < last - 0.05 or ts > last + 0.5):
            while pending:
                yield sample(*pending.popleft())
            windows.clear()
            if ts < last:
                decoder = Decoder()
        last = ts
        while pending and ts - pending[0][0] > 0.050 + EPS:
            yield sample(*pending.popleft())
        values = decoder.decode(frame)
        if frame.can_id == PCM_REPLY:
            # OBD is sampled by PID in the decoder, never joined by CAN ID.
            continue
        if frame.can_id == anchor:
            # Freeze before the CAN lookahead so no future OBD data leaks in.
            pending.append((ts, values, decoder.obd_at(ts)))
        else:
            if frame.can_id not in windows:
                windows[frame.can_id] = deque(maxlen=128)
            windows[frame.can_id].append((ts, values))
    while pending:
        yield sample(*pending.popleft())


def convert(src, dest, anchor=0x420):
    src, dest = Path(src), Path(dest)
    start = recording_start(src)
    if dest.exists():
        raise FileExistsError(f"出力先が既に存在するため中止　{dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    prev, count, gears = None, 0, 0
    # Publish only complete conversions. An existing file is never opened for writing.
    with tempfile.TemporaryDirectory(dir=dest.parent) as work:
        tmp = Path(work) / "results.tmp"
        with tmp.open("w", encoding="utf-8-sig", newline="") as f:
            out = csv.writer(f)
            out.writerow(["time_s", "gap_s", *SNAPSHOT_FIELDS])
            for s in aligned_frames(iter_frames(src), anchor):
                dt = "" if prev is None else f"{s.timestamp-prev:.6f}"
                out.writerow([f"{s.timestamp-start:.6f}", dt, *snapshot_row(s)])
                prev = s.timestamp
                count += 1
                gears += s.gear != "--"
        if count == 0:
            raise ValueError(f"基準ID 0x{anchor:X} の有効なフレームがない")
        if sys.platform == "win32":
            tmp.rename(dest)
        else:
            dest.hardlink_to(tmp)
    return count, gears


def main(argv=None):
    p = argparse.ArgumentParser(description="RX-8 CAN CSV converter")
    p.add_argument("inputs", type=Path, nargs="+", help="diCAN / raw CSV files")
    p.add_argument("--anchor", choices=["420","201"], default="420",
                   help="420 = temperature cadence, 201 = rpm/speed cadence")
    p.add_argument("--out", type=Path, help="output directory (default: beside input)")
    args = p.parse_args(argv)
    errors = 0
    for path in args.inputs:
        dest = (args.out or path.parent) / (path.stem + "_decoded_" + args.anchor + ".csv")
        try:
            count, gears = convert(path, dest, int(args.anchor, 16))
            print(f"{dest}    {count:,} rows, {gears:,} gear estimates", flush=True)
        except (ValueError, OSError, OverflowError) as exc:
            print(f"{path.name}  {exc}", file=sys.stderr)
            errors += 1
    return int(errors > 0)


if __name__ == "__main__":
    raise SystemExit(main())
