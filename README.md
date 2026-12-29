# RX-8 Logger for PC

マツダ RX-8 SE3P 前期 Type S・6MT 向けの CAN ロガー。Windows PC と DSD TECH SH-C31G で HS-CAN（500 kbps）を記録し、メーターと波形で確認できる。

**C109 読者向け**　[CAN ID・換算式と OBD の対応表](docs/RX8_CAN_20261229_signal_map_rev02.md) ・ [操作手順](README.txt) ・ [サンプル CSV](samples/)

## ソースからの起動

Windows 10 / 11（x64）で Python 3.12 と Tk を用意する。GitHub の **Code → Download ZIP** から入手した場合は展開し、README.md があるフォルダーで PowerShell を開く。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r app\requirements.txt
.\.venv\Scripts\python.exe app\boot.py
```

## v0.3.0 を車両なしで試す

起動後、USB アダプターをつながずに次の操作を試せる。

1. **CAN模擬 30秒** で通常の CAN を模したログを再生する。2速から4速まで加速し、20秒後にブレーキが入る。**メーター** で回転数と車速、**波形** でブレーキの切り替わりを確認する。このログに OBD 応答は含まれない。
2. 再生が終わったら **OBD模擬** を選ぶ。**燃料・OBD** で触媒温度、O₂、空燃比の表示を試せる。20秒間の合成データで、車両への送信はない。

## 実車で使うとき

起動時は **CAN受信のみ**（Listen Only）。通常の CAN を記録しながら ECU に問い合わせる場合は、停止中に **CAN受信 ＋ OBD診断** を選び、ログ開始時に送信を確認する。対応する SH-C31G のファームウェアは 1.5 または 1.5.1。標準 OBD の Mode 01 で対応する現在値を照会する。

- 実車での OBD 応答は未確認。対象 ECU が返す項目だけを表示する。触媒温度は ECU の推定値の場合がある。
- 空燃比（AFR）は前側センサーの λ × 14.7 で換算する。通常 CAN の 0x240 から推定した燃料補正は OBD 応答と別に扱う。
- 停車してから操作し、ほかの診断機との同時送信を避ける。終了前に生 CSV と換算 CSV をそれぞれ保存する。

## テストと変換

```powershell
.\.venv\Scripts\python.exe app\boot.py --self-test
.\.venv\Scripts\python.exe app\boot.py --convert --out converted samples\sample_30s.csv
```

[操作手順](README.txt)の EXE と CMD は配布用。ソース版では上の Python コマンドを使う。配布用の実行ファイル、Python ランタイム、外部ライブラリの配布アーカイブ、実車の元ログ6本は Git の対象外。サンプルはすべて合成データ。実車の走行記録は含まない。

## PC 版の履歴

保存していた各版のソースから公開用の履歴を再構成した。v0.2.0 以降の走行デモとサンプルの画面表示は公開用に差し替えている。

| バージョン | 元ファイル保存日（日本時間） | 内容 |
|---|---|---|
| [`pc-initial`](https://github.com/kayserworks/rx8-logger/tree/f70dede7408001ec2347e211cffcc6893a99fb83) | 2026-07-16 | 初代 SLCAN 版。版番号なし |
| [`v0.2.0`](https://github.com/kayserworks/rx8-logger/tree/a02f9905e36dac625f6e08f76b6782fdcf7cce15) | 2026-12-29 | SH-C31G 対応、CSV 再生と換算 |
| `v0.3.0` | 2026-12-30 | CAN・OBD 同時記録、燃料補正照合 |

[信号対応表](docs/RX8_CAN_20261229_signal_map_rev02.md) ・ [第三者ソフトウェア](docs/ThirdParty.txt)
