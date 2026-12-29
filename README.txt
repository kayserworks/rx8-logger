RX-8 CAN Logger　 Windows x64　 v0.2.0
SE3P 前期型 Type S 6MT ／ 2026-12-29 実車ログ信号表 Rev.01

GitHubのソース版はREADME.mdの手順で起動し、下の手順3から操作する。
EXE、CMD、同梱ランタイムに関する記述はWindows配布パッケージ向け。

■ まずUSBなしで確認

1. ZIPをすべて展開する。例　C:\work\RX8_Logger_Win64
2. RX8_Logger.exe を開く。app と runtime は同じ場所に置いておく。
3. 「30秒の模擬サンプル」を押すと、メーターが開いて再生が始まる。
4. 「波形」を押す。30秒の合成データで、加速、巡航、減速を再現する。
   2～4速の推定やブレーキの切り替わりを確認できる。

Windows 10 / 11 の x64 PC向け。Python 3.12、Tk、USB用ライブラリを同梱。
通常の起動にPythonの別途インストールやPowerShellの設定変更は不要。
起動用EXEはコード署名なし。発行元を確認できない場合は実行しない。
USB機器は「ログ開始」を押すまで開かない。

■ diCANの実車CSVを再生

1. 「CSVを開く」で元のdiCAN出力を選ぶ。EXEにCSVを1本ドロップしてもよい。
2. 0.25～16倍の倍率を選ぶ。「一時停止」「再開」で見たい箇所を確認する。
3. 「メーター」「波形」は別ウィンドウ。表示中のログ行は画面用に間引く。
4. 「停止」または末尾到達後に「換算CSV保存」を押す。途中停止ならそこまでを出力する。
   停止すると現在値は消える。波形と保存データは次の読み込みまで残る。

入力はUTF-8のdiCAN生ログ、旧版または今回のPC生ログ、Pi版のraw_can.csv。
前回の解析結果や今回の換算済みCSVは再生用の入力には使わない。
diCANで500000以外と明記されたログは受け付けない。チャンネル付きの生ログでは
can0だけを換算する。旧PC版で通信速度を記録していない分はHS-CANのものを選ぶ。
公開版のサンプルはすべて模擬データ。CAN模擬の時刻は経過秒を使う。

■ SH-C31Gのライブ受信

1. 停車中に操作する。機器を使っているdiCANなどを終了する。
2. SH-C31Gを1台だけUSB接続する。対象はDSD TECH gs_usb版。
3. 「SH-C31G / gs_usb」を選ぶ。500 kbps・Classic CAN・Listen Only固定。
4. 「ログ開始」を押して受信件数の増加を確認する。
5. 「停止」後、「生CSV保存」で元のフレームを保存する。
6. 必要なら続けて「換算CSV保存」で約10 Hzの値を保存する。
7. 保存完了の表示を待つ。次の記録を始めると前回のデータをクリアする。

重要　生ログは受信中に一時ファイルに書き込む。自動保存はしない。
終了前に「停止」→「生CSV保存」を実行する。「換算CSV保存」だけでは
個々のフレームを復元できない。保存先には別々のファイル名を選ぶ。

USB機器が見つからないとき
・デバイスマネージャーでWinUSBの認識、接続台数と他アプリの使用状況を確認。
・機器名 SH-C31x、USB ID 1D50:606F、REV_0217（FW 1.5.1）を想定。
  REV_0215とREV_0200も製品名・クロック・機能を照合してから接続する。
・旧 canable2 gs_usb や、Listen Onlyを確認できない機器では開始しない。
・USB制御要求は受信設定・停止に使用。CAN送信機能やファーム更新機能はない。
・COMポートで使う旧版アダプターは「USB Serial / SLCAN」を選択。
  SLCANの初期化とListen Onlyは既定でON。実際の対応は機器に依存する。
  500000 bps以外のSLCAN記録は生ログのみ。gs_usb用にはCOMを選択しない。

■ ファイル全体を一括変換

CSV_Convert.cmd を開き、元のCSVを選択する。複数選択可。再生を待つ必要はない。
元のCSVと同じ場所に「元の名前_decoded_420.csv」を作る。同じ名前があれば上書きせず停止。
既定は水温0x420の受信ごとに1行。time_s はdiCANの記録開始からの秒数、
gap_s は出力行の間隔、timestamp はUNIX秒。開始ヘッダーのないdiCANは相対秒。
各信号の最も近い受信時刻を前後20 ms（0x240、0x250、0x420、0x4C0は50 ms）から選択。
ギア判定には0x201と0x231の相互の時刻差も20 ms以内という条件を加える。
速度・回転数を細かく見るには、展開先で以下を実行する。

  .\CSV_Convert.cmd --anchor 201 --out ".\converted" "C:\work\drive.csv"

GUIの換算CSVは受信済みの値を約100 msごとに保存する。absolute_time はPCの
ローカル日時、relative_seconds は最初の受信からの経過秒。先のフレームを待たないので、
一括変換のサンプリング時刻や変速境界とは少し差が出る。比較解析には一括変換を推奨。

■ 表示と保存列

常用　rpm、speed_kph、coolant_c、brake
照合　coolant_240_c、brake_203、wheel_4b1_b0_kph など
候補　iat_est_c（吸気温）、park_est（駐車ブレーキ）、gear（推定1～6速）
輪速　wheel_b0_kph、wheel_b2_kph、wheel_b4_kph、wheel_b6_kph
　　　0x4B0の並び順。タイヤの前後左右は未確定。車速は0x201から算出。
距離　trip_est_m、trip_4c0_est_m は0x420 B1と0x4C0 B0からそれぞれ計算。
　　　連続75～125 ms・非ゼロ・増分32以下の区間だけ、1カウント0.392 mで合計。
　　　欠測中の走行分は含まない。2列は合算しない。実距離は未校正。
生値　steering_raw、drive_231_raw、counter_420_raw、counter_4c0_raw、
　　　b6_201_raw、b6_215_raw、b6_250_raw、u45_250_raw、b0_430_raw
　　　舵角は符号付きの生値。B6はアクセル開度やブレーキ圧として換算しない。
　　　0x231は255（0xFF）のときだけギア推定に使用。15（0x0F）をNと決めない。
　　　車速15 km/h超、回転数÷車速が各段の基準値から±2%以内で推定。
未取得・無効は画面で --、CSVで空欄。ONは1、OFFは0。油温・油圧・燃費・
触媒温度は未特定。旧版の油温候補0x240 B3は照合用水温に修正した。
詳しいバイト位置、係数、受信全20 IDは docs の信号対応表を参照。

■ 診断とソース

SelfTest.cmd でライブラリ読み込み、単体テスト、サンプルと画面の起動を確認できる。
実車のUSB受信試験は行わない。Windows実機での起動と実車へのUSB接続は未確認。
app にPythonソースと起動用Cソース、テストを収録。ソースから直接起動する場合は
Python 3.10以上とTkを使う。ライブ受信時の依存関係は app\requirements.txt に記載。

  .\runtime\python.exe -I -B .\app\boot.py --meter --replay ".\samples\sample_30s.csv"

起動用EXEのビルド例（Zig 0.13.0）

  zig cc -target x86_64-windows-gnu -O2 -s -Wl,--subsystem,windows app/launcher.c app/launcher.rc -o RX8_Logger.exe

機器の識別とファーム差異の資料
https://github.com/dsdtech-official/can-adapters/blob/main/SH-C31G/examples/python-gsusb.py
https://github.com/dsdtech-official/can-adapters/blob/main/SH-C31G/examples/README.md
