# RX-8 Logger for PC

> [!WARNING]
> **「CAN受信 ＋ OBD診断」は v0.3.1 でも試験中。v0.3.0 の実車試験では正常に動作しなかった。**
> CAN エラーを検出し、ロガーが診断要求を送信する前に受信専用に切り替わった。
> **実車での記録には「CAN受信のみ」（Listen Only）を使用すること。** OBD の表示は車両を接続せずに「OBD模擬」で確認できる。

マツダ RX-8 SE3P 前期 Type S・6MT 向けの CAN ロガー。Windows PC と DSD TECH SH-C31G で HS-CAN（500 kbps）を記録し、メーターと波形で確認できる。

**C109 読者向け**　[CAN ID・換算式と OBD の対応表](docs/RX8_CAN_20261229_signal_map_rev02.md) ・ [操作手順](README.txt) ・ [サンプル CSV](samples/)

## v0.3.1　LUFI X1 の応答を受信する

1. 停車中に LUFI X1 と SH-C31G を同じ HS-CAN に接続する。X1 で触媒温度を含む5項目の読み出しを開始する。
2. ロガーで **SH-C31G / gs_usb → CAN受信のみ → ログ開始** を選ぶ。ロガーは診断要求もフロー制御も送信しない。
3. 5項目がそろうと **LUFI X1** タブに触媒温度 B1S1、吸入空気量、冷却水温、回転数、車速と温度グラフが表示される。**波形 → X1** では項目ごとの推移を確認できる。
4. 停止後に **生CSV保存** で元のフレームを残す。**X1 CSV保存** で完全な応答だけを1件1行で保存できる。

**CSVを開く** から、旧版の PC 生ログまたは結合後の14バイトと受信完了日時を含む X1 復元済み CSV を選ぶ。USB 接続は不要。復元済み CSV では5項目だけを再生し、記録の空白時間も維持する。一般の「換算CSV」は再生用の形式に含まれない。

対応範囲は標準 ID `0x7E8` の Mode 01 応答で、PID `0C / 0D / 05 / 10 / 3C` が各1個入った14バイトの形式。X1 本体の識別は行わない。要求する項目が変わると検出できない場合がある。O₂ と空燃比はこの5項目には含まれない。ECU の応答が途切れると現在値は消え、停止後は X1 タブに最終受信値が残る。

## ソースからの起動

Windows 10 / 11（x64）で Python 3.12 と Tk を用意する。GitHub の **Code → Download ZIP** から入手した場合は展開し、README.md があるフォルダーで PowerShell を開く。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r app\requirements.txt
.\.venv\Scripts\python.exe app\boot.py
```

## 車両なしで試す

**X1模擬** で [12秒の合成ログ](samples/X1_simulation_12s.csv) を再生する。正常時は X1 が40件、TX が0件、最後の触媒温度が716.0 ℃になる。ほかに以下の模擬ログを収録。

1. **CAN模擬 30秒** で通常の CAN を模したログを再生する。2速から4速まで加速し、20秒後にブレーキが入る。**メーター** で回転数と車速、**波形** でブレーキの切り替わりを確認する。このログに OBD 応答は含まれない。
2. 再生が終わったら **OBD模擬** を選ぶ。**燃料・OBD** で触媒温度、O₂、空燃比の表示を試せる。20秒間の合成データで、車両への送信はない。

## 実車で使うとき

起動時の設定は **CAN受信のみ**。実車ではこの設定のまま記録する。

- 試験中の送信機能は SH-C31G のファームウェア 1.5 または 1.5.1 を対象とする。標準 OBD の Mode 01 を使用する。
- 他の診断機が送った要求への応答も生 CSV に記録される。これだけではロガー自身が送信に成功したかは判定できない。
- 1フレームの単一 PID 応答と、上記 X1 形式の分割応答を自動で換算する。X1 併用時は送信モードを選ばない。
- 触媒温度は ECU の推定値の場合がある。
- 空燃比（AFR）は前側センサーの λ × 14.7 で換算する。通常 CAN の 0x240 から推定した燃料補正は OBD 応答と別に扱う。
- 停車してから操作し、ほかの診断機との同時送信を避ける。終了前に生 CSV と換算 CSV をそれぞれ保存する。

## テストと変換

```powershell
.\.venv\Scripts\python.exe app\boot.py --self-test
.\.venv\Scripts\python.exe app\boot.py --convert --out converted samples\sample_30s.csv
.\.venv\Scripts\python.exe app\boot.py --convert --anchor x1 --out converted samples\X1_simulation_12s.csv
```

一括変換の `--anchor x1` は完全な5項目応答の受信完了ごとに1行を出力する。通常の換算 CSV で保持された同じ値が繰り返し現れる場合は、GUI で保存した `x1_complete` が 1 の行を参照する。

[操作手順](README.txt)の EXE と CMD は配布用。ソース版では上の Python コマンドを使う。配布用の実行ファイル、Python ランタイム、外部ライブラリの配布アーカイブ、実車の元ログは Git の対象外。サンプルはすべて合成データ。実車の走行記録は含まない。

## PC 版の履歴

保存していた各版のソースから公開用の履歴を再構成した。v0.2.0 以降の走行デモとサンプルの画面表示は公開用に差し替えている。

| バージョン | 元ファイル保存日（日本時間） | 内容 |
|---|---|---|
| [`pc-initial`](https://github.com/kayserworks/rx8-logger/tree/f70dede7408001ec2347e211cffcc6893a99fb83) | 2026-07-16 | 初代 SLCAN 版。版番号なし |
| [`v0.2.0`](https://github.com/kayserworks/rx8-logger/tree/a02f9905e36dac625f6e08f76b6782fdcf7cce15) | 2026-12-29 | SH-C31G 対応、CSV 再生と換算 |
| `v0.3.0` | 2026-12-30 | CAN 受信・OBD 模擬、OBD 送信は試験中 |
| `v0.3.1` | 2026-12-30 | LUFI X1 形式の受信専用解析・表示・CSV 再生と保存 |

[信号対応表](docs/RX8_CAN_20261229_signal_map_rev02.md) ・ [第三者ソフトウェア](docs/ThirdParty.txt)
