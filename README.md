# RX-8 Logger for PC

マツダ RX-8 SE3P 前期 Type S・6MT 向けの CAN ロガー。Windows PC と DSD TECH SH-C31G で HS-CAN（500 kbps）を記録し、メーターと波形で確認できる。

## v0.2.0

SH-C31G の Listen Only 受信、模擬データ再生、CSV 変換に対応。HS-CAN 500 kbps 用。

## ソースからの起動

Windows 10 / 11（x64）で Python 3.12 と Tk を用意する。GitHub の **Code → Download ZIP** から入手した場合は展開し、README.md があるフォルダーで PowerShell を開く。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r app\requirements.txt
.\.venv\Scripts\python.exe app\boot.py
```

## テストと変換

```powershell
.\.venv\Scripts\python.exe app\boot.py --self-test
.\.venv\Scripts\python.exe app\boot.py --convert --out converted samples\sample_30s.csv
```

[操作手順](README.txt)の EXE と CMD は配布用。ソース版では上の Python コマンドを使う。配布用の実行ファイル、Python ランタイム、外部ライブラリの配布アーカイブ、実車の元ログ6本は Git の対象外。サンプルはすべて合成データ。実車の走行記録は含まない。

## PC 版の履歴

| バージョン | 元ファイル保存日（日本時間） | 内容 |
|---|---|---|
| [`pc-initial`](https://github.com/kayserworks/rx8-logger/tree/f70dede7408001ec2347e211cffcc6893a99fb83) | 2026-07-16 | 初代 SLCAN 版。版番号なし |
| `v0.2.0` | 2026-12-29 | SH-C31G 対応、CSV 再生と換算 |

[信号対応表](docs/RX8_CAN_20261229_signal_map_rev01.md) ・ [第三者ソフトウェア](docs/ThirdParty.txt)
