"""Read diCAN, Pi raw_can.csv and PC raw_log CSV without GUI or CAN drivers."""
from __future__ import annotations

import csv
from codecs import BOM_UTF8
import math
import re
from contextlib import closing
from datetime import datetime
from operator import itemgetter
from pathlib import Path
from typing import Iterator

from .model import CanFrame


_DICAN = ("time_s", "dir", "id", "ext", "fd", "rtr", "len", "data")
_PI = ("timestamp", "channel", "can_id", "extended", "remote", "dlc", "data_hex")
_PC = ("absolute_time", "relative_seconds", "data")


def _unix(text: str) -> float:
    # diCAN exports a seventh fractional digit and Z. Normalize for Python 3.10.
    text = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), text.strip(), count=1)
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _flag(text: str) -> bool:
    if text == "0":
        return False
    if text == "1":
        return True
    raise ValueError(f"フラグは0か1で指定 ({text!r})")


def _frame(
    timestamp: float, channel: str, ident: str, data: str, dlc: int,
    extended: bool, remote: bool, fd: bool = False, error: bool = False,
) -> CanFrame:
    # Keep datetime.fromtimestamp() in range also at UTC+14.
    if not math.isfinite(timestamp) or not 0 <= timestamp <= 253402214400:
        raise ValueError("時刻が範囲外")
    if not channel:
        raise ValueError("channelが空")
    can_id = int(ident, 16)
    if not 0 <= can_id <= (0x1FFFFFFF if extended or error else 0x7FF):
        raise ValueError(f"CAN IDが範囲外 ({ident})")
    payload = bytes.fromhex(data)
    if not 0 <= dlc <= (64 if fd else 8) or len(payload) != (0 if remote else dlc):
        raise ValueError(f"データ長が不正 (DLC={dlc}, 実長={len(payload)})")
    return CanFrame(timestamp, channel, can_id, payload, extended, remote, fd, error)


def parse_slcan(text: str, timestamp: float, channel: str = "can0") -> CanFrame | None:
    """Skip adapter replies. Accept classic SLCAN with optional 4-digit hardware time."""
    text = text.strip()
    if not text or text[0] not in "tTrR":
        return None
    extended, remote = text[0] in "TR", text[0] in "rR"
    i = 9 if extended else 4
    if len(text) <= i:
        raise ValueError("SLCANヘッダの長さが不正")
    dlc = int(text[i], 16)
    end = i + 1 + (0 if remote else 2 * dlc)
    if len(text) not in (end, end + 4) or not re.fullmatch("[0-9A-Fa-f]+", text[1:]):
        raise ValueError("SLCANデータの長さまたは形式が不正")
    return _frame(timestamp, channel, text[1:i], text[i+1:end], dlc, extended, remote)


def _records(path: str | Path) -> Iterator[tuple[float, CanFrame]]:
    path = Path(path)
    start = None
    found = False
    with path.open("rb") as src:
        # Decode one physical line at a time to report the correct line even for bad UTF-8.
        if src.read(len(BOM_UTF8)) != BOM_UTF8:
            src.seek(0)
        rows = csv.reader((s.decode("utf-8") for s in src), strict=True)
        try:
            for row in rows:
                if not row:
                    continue
                if not row[0].startswith("#"):
                    break
                key, _, value = row[0][1:].partition(":")
                key = key.strip().lower()
                if key == "started":
                    start = _unix(value.strip().split(" (")[0])
                if key == "bitrate" and value.strip().split()[:1] != ["500000"]:
                    raise ValueError("この信号表はHS-CAN 500000 bps専用")
            else:
                raise ValueError("CSVヘッダが見つからない")
            header = [item.strip().lower() for item in row]
            if len(header) != len(set(header)):
                raise ValueError("CSV列名が重複")
            for layout in (_DICAN, _PI, _PC):
                if all(label in header for label in layout):
                    break
            else:
                raise ValueError("diCAN・Pi・PCの生ログCSVを指定（変換済みCSVは対象外）")
            extract = itemgetter(*(header.index(name) for name in layout))
            extra = {name: header.index(name) for name in ("channel", "fd", "error") if name in header}
            if layout == _DICAN:
                start = start or 0.0
            else:
                start = None
            for row in rows:
                if not row or row[0].startswith("#"):
                    continue
                if len(row) != len(header):
                    raise ValueError(f"列数が不正 ({len(row)}列、期待値は{len(header)}列)")
                if layout == _DICAN:
                    sec, direction, ident, ext, fd, rtr, length, data = extract(row)
                    if direction.lower() == "tx":
                        continue
                    if direction.lower() != "rx":
                        raise ValueError(f"不明な送受信方向 ({direction!r})")
                    frame = _frame(
                        start + float(sec), "can0", ident, data, int(length),
                        _flag(ext), _flag(rtr), _flag(fd),
                        "error" in extra and _flag(row[extra["error"]]),
                    )
                elif layout == _PI:
                    ts, channel, ident, ext, rtr, dlc, data = extract(row)
                    frame = _frame(
                        float(ts), channel.strip(), ident, data, int(dlc),
                        _flag(ext), _flag(rtr),
                        "fd" in extra and _flag(row[extra["fd"]]),
                        "error" in extra and _flag(row[extra["error"]]),
                    )
                else:
                    absolute, _, text = extract(row)
                    channel = row[extra["channel"]].strip() if "channel" in extra else "can0"
                    frame = parse_slcan(text, _unix(absolute), channel)
                    if frame is None:
                        continue
                if start is None:
                    start = frame.timestamp
                found = True
                yield start, frame
            if not found:
                raise ValueError("受信フレームがない")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{path.name} {rows.line_num + 1}行目: UTF-8で読み取れない") from exc
        except (csv.Error, ValueError, OverflowError) as exc:
            raise ValueError(f"{path.name} {max(1, rows.line_num)}行目: {exc}") from exc


def iter_frames(path: str | Path) -> Iterator[CanFrame]:
    """Stream frames in capture order, retaining repeated and decreasing host timestamps."""
    for _, frame in _records(path):
        yield frame


def recording_start(path: str | Path) -> float:
    """UNIX seconds for time zero, or zero for diCAN without a started header."""
    with closing(_records(path)) as records:
        return next(records)[0]
