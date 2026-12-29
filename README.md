# RX-8 Logger for PC

マツダ RX-8 SE3P 前期 Type S・6MT 向けの CAN ロガー。初代の PC 版を収録。

## 初代 SLCAN 版

保存日　2026-07-16。元ファイルに版番号がないため、ここでは `pc-initial` と表記する。

Python 3.10 以上と Tk、pySerial を用意して起動する。

```powershell
py -m pip install pyserial
py .\app\rx8_slcan_logger_gui.py
```

当時の暫定デコードを含む。温度・圧力などの解釈は未検証。
