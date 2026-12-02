# SwitchBot 洗濯機稼働監視システム

SwitchBot公式 Cloud API v1.1 からスマートプラグの状態を取得し、日本時間の日付ごとにCSVへ蓄積します。Python 3.9以上が必要です。Raspberry Pi 3（Raspberry Pi OS）と Windows で同じPythonコードを使用します。

## 1. SwitchBotの認証情報を取得する

1. SwitchBotアプリを最新版に更新し、対象のスマートプラグを登録します。アプリでプラグがオンラインであることと、機種にクラウドサービス設定がある場合は有効であることを確認します。
2. アプリの「プロフィール」→「設定」→「アプリバージョン」を開き、バージョン表示を10回タップして開発者向けオプションを表示します。表示名はアプリのバージョンによって異なります。
3. 「開発者向けオプション」でトークンとシークレットを取得します。後述の `.env` に設定します。

## 2. Windowsで確認する

GitとPythonを導入済みのPowerShellで実行します。既存のチェックアウトを使う場合は、そのフォルダで仮想環境の作成から実行してください。

```powershell
git clone https://github.com/sekobass/switchbot-washer-monitor.git
Set-Location switchbot-washer-monitor
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
if (!(Test-Path .env)) { Copy-Item .env.example .env }
if (!(Test-Path config.ini)) { Copy-Item config.example.ini config.ini }
notepad .env
```

`.env` の `SWITCHBOT_TOKEN=` と `SWITCHBOT_SECRET=` の右辺にアプリで取得した値を入力します。同名の環境変数が設定されている場合は環境変数を優先します。標準ライブラリのみを使うため、pipで追加取得するライブラリはありません。

```powershell
.\.venv\Scripts\python.exe -m washer_monitor devices
notepad config.ini
```

一覧でプラグのデバイス名・ID・機種を確認し、`config.ini` の `device_id =` に対象のIDを設定します。間隔を変更する場合は `interval_seconds = 20` の数値を変更します（10〜86400秒）。設定は次の起動時に反映されます。

```powershell
.\.venv\Scripts\python.exe -m washer_monitor monitor
```

正常取得を確認したら Ctrl+C で停止します。再起動するときは同じコマンドを実行します。CSVとログを確認するには次を実行します。

```powershell
Get-ChildItem data\washer_*.csv
Get-Content logs\monitor.log -Encoding utf8 -Tail 30
```

Excelで開くときは監視を停止するか、CSVを別の場所へコピーして開いてください。Excelが元のファイルをロックすると追記が失敗する場合があります。

## 3. Raspberry Piに導入する

専用の systemd ユーザーサービスを使います。以下は運用する一般ユーザーで実行してください。GitまたはPythonの仮想環境機能がない場合は、最初に次を実行します。

```bash
sudo apt-get update
sudo apt-get install -y git python3 python3-venv
```

```bash
cd "$HOME"
git clone https://github.com/sekobass/switchbot-washer-monitor.git
cd "$HOME/switchbot-washer-monitor"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
(test -e .env || install -m 600 .env.example .env)
(test -e config.ini || cp config.example.ini config.ini)
nano .env
```

Windowsの手順と同様に認証情報を入力して保存します。一覧から対象のIDを取得し、設定ファイルを編集します。

```bash
.venv/bin/python -m washer_monitor devices
nano config.ini
.venv/bin/python -m washer_monitor monitor
```

最初のCSVが生成されることを確認し、Ctrl+Cで停止してから自動起動を設定します。

```bash
cd "$HOME/switchbot-washer-monitor"
mkdir -p "$HOME/.config/systemd/user"
install -m 644 deploy/switchbot-washer-monitor.service "$HOME/.config/systemd/user/"
sudo loginctl enable-linger "$(id -un)"
systemctl --user daemon-reload
systemctl --user enable --now switchbot-washer-monitor.service
systemctl --user status switchbot-washer-monitor.service --no-pager
```

`enable-linger` はログイン前からこのユーザーの systemd マネージャーを起動します。同じユーザーの他の有効なユーザーサービスも対象になるため、分離したい場合は監視用の一般ユーザーで導入してください。サービスの二重起動は同じチェックアウト内のOSロックで防ぎます。

### 確認・停止・再起動

```bash
cd "$HOME/switchbot-washer-monitor"
ls -l data/
tail -n 30 logs/monitor.log
journalctl --user -u switchbot-washer-monitor.service -n 50 --no-pager
```

```bash
systemctl --user stop switchbot-washer-monitor.service
```

```bash
systemctl --user restart switchbot-washer-monitor.service
```

### GitHubの更新を適用する

Raspberry Piで実行します。`git pull --ff-only` が失敗した場合は、ブランチの状態を確認してから残りの作業を行ってください。

```bash
cd "$HOME/switchbot-washer-monitor"
git pull --ff-only &&
  .venv/bin/python -m pip install -r requirements.txt &&
  .venv/bin/python -m unittest discover -s tests -v &&
  install -m 644 deploy/switchbot-washer-monitor.service "$HOME/.config/systemd/user/" &&
  systemctl --user daemon-reload &&
  systemctl --user restart switchbot-washer-monitor.service
```

Windowsでは実行中の監視を Ctrl+C で停止してから更新します。

```powershell
git pull --ff-only
if ($LASTEXITCODE -eq 0) {
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    if ($LASTEXITCODE -eq 0) { .\.venv\Scripts\python.exe -m unittest discover -s tests -v }
}
```

更新とテストが成功したら監視コマンドを再実行します。

## 4. CSVとAPI仕様

ファイルは `data/washer_YYYY-MM-DD.csv` です。取得結果ごとにUTF-8 BOM付きCSVへ追記し、ヘッダーは新規ファイル作成時に書き込みます。時刻は取得結果を受け取った側の日本時間（UTC+09:00）です。`result=ok` はAPI取得成功、`result=error` は失敗で、失敗理由は `error_code` に残ります。欠損・非対応測定値は空欄で、APIが実際に返した数値の0は保存します。

| CSV列 | API項目・意味 | 単位・機種 |
| --- | --- | --- |
| `power_state` | 通常のPlugの文字列 `power`、EU/ITの `switchStatus`、応答にON/OFFの `powerState` がある場合はその値 | ON/OFF。JP/USの公式ステータス表では電源状態が未記載 |
| `voltage_v` | `voltage` | V、Plug Mini JP/US/EU/IT |
| `current_a` | `electricCurrent` を1,000で除算 | APIはmA、CSVはA、Plug Mini JP/US/EU/IT |
| `instant_power_w` | 数値の `power` | 瞬時電力 W、Plug Mini EU/IT |
| `weight_api_raw` | `weight` の原値 | Plug Mini JP/US。公式表は「1日に消費した電力、Watts」と記載。日単位の項目で、瞬時WやWhへの換算には使用しない |
| `daily_usage_minutes` | `electricityOfDay` | 日間使用時間、分、Plug Mini JP/US |
| `daily_energy_watt_minutes` | `usedElectricity` | 日間積算電力量、W·分、Plug Mini EU/IT |

JP/USの公式資料にある `powerState` はWebhook側の項目です。定期取得するステータスAPIの応答に状態値がなければ空欄になります。機器の使用時間は洗濯機自体の稼働時間とは異なります。

仕様参照 [SwitchBot API v1.1](https://github.com/OpenWonderLabs/SwitchBotAPI) · [Plug](https://github.com/OpenWonderLabs/SwitchBotAPI/blob/main/devices/plugs-switches/plug.md) · [JP](https://github.com/OpenWonderLabs/SwitchBotAPI/blob/main/devices/plugs-switches/plug-mini-jp.md) · [US](https://github.com/OpenWonderLabs/SwitchBotAPI/blob/main/devices/plugs-switches/plug-mini-us.md) · [EU](https://github.com/OpenWonderLabs/SwitchBotAPI/blob/main/devices/plugs-switches/plug-mini-eu.md) · [IT](https://github.com/OpenWonderLabs/SwitchBotAPI/blob/main/devices/plugs-switches/plug-mini-it.md)

## 5. API制限と障害時の確認

- 通常取得は20秒間隔で24時間あたり4,320回、60秒間隔で1,440回です。公式上限は1日10,000回で、超過は `Unauthorized` と案内されています。このプログラムは安全側に、同じチェックアウトで直近24時間の送信試行を `state/api.sqlite3` に記録します。一覧取得と再試行も含みます。別のアプリや別のチェックアウトの呼び出しはSwitchBot側の上限に影響します。
- 一時障害では最初の失敗から10秒後に1回再試行します。連続失敗時は再試行までの最低待機時間を指数的に伸ばし、その下限を最大15分に設定します。実際の取得は待機終了後の次の予定時刻に行い、通過した取得時刻は飛ばします。
- HTTP 401/429またはAPI本体の `Unauthorized` を受け取ると少なくとも1時間待ちます。HTTP応答により長い `Retry-After` があれば従います。待機期限は再起動後も有効です。認証不備でも401になり得るため、認証情報と端末時刻も確認してください。
- `communication_error` が続く場合はネットワーク、端末のDNS、SwitchBotアプリでのプラグのオンライン状態を確認します。通信が復旧すれば次の予定された試行から取得を再開します。
- CSV保存失敗時は `logs/monitor.log` を確認し、空き容量・書き込み権限・既存CSVのヘッダー・Excelによるロックを確認します。ログは1 MiBごとに切り替え、過去3世代を保持します。
- 実際の認証情報、設定、データ、ログ、API制限の状態ファイルはローカルに保管します。取得後の分析に必要なCSVは適宜バックアップしてください。

## 6. 残り時間ダッシュボード（β版）

家庭内LANから洗濯機の状態や終了予測を確認できます。収集サービスが書き出す `data/washer_YYYY-MM-DD.csv` を読み取り、アクセス時に最大20秒間隔で更新し、通常の収集中は最新CSVへの追記分だけを読みます。画面も20秒ごとに更新します。20秒間隔の新しいデータと60秒間隔の既存CSVを併用できます。再起動時はCSVから状態と履歴を復元します。通知はSwitchBotアプリで確認してください。

### Raspberry Piへの導入

既存の収集サービスを設定済みのユーザーで実行します。初回はダッシュボードを含むブランチをチェックアウトしてから実行します。

```bash
cd "$HOME/switchbot-washer-monitor"
.venv/bin/python -m pip install -r requirements-dashboard.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest discover -s tests_dashboard -v
mkdir -p "$HOME/.config/systemd/user"
install -m 644 deploy/switchbot-washer-dashboard.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now switchbot-washer-dashboard.service
systemctl --user status switchbot-washer-dashboard.service --no-pager
hostname -I
```

同じLAN内の端末で `http://<Raspberry-PiのLAN内IPv4アドレス>:8080/` を開きます。8080番を使う別のサービスがある場合は、次の設定で空きポートを指定します。画面とAPIはアクセス認証なしで家庭内LANの端末から閲覧できます。ルーターでポート転送を設定せず、外部公開用のプロキシにも接続しないでください。必要に応じて `host` にPiの固定LAN内IPv4アドレスを指定できます。

### 設定と運用

`config.ini` の既存の `[monitor]` を使って読み取り対象を選びます。`[monitor]` の `interval_seconds = 20` が収集間隔です。既に20秒で収集中なら設定の再編集や収集サービスの再起動は不要です。次の `[dashboard]` は省略可能です。値を変更した場合はダッシュボードを再起動します。

```ini
[dashboard]
host = 0.0.0.0
port = 8080
start_a = 0.5
end_a = 0.12
end_seconds = 300
max_gap_seconds = 90
bridge_gap_seconds = 150
resume_window_seconds = 120
stale_seconds = 150
```

- 運転開始前は、0 Aを電源OFF、0 A超で `start_a` 未満を準備中と判定します。`start_a` 以上の最初の観測を運転開始とします。
- 運転中に `end_a` 以下を観測すると終了候補になります。低電流が `end_seconds` 以上続くと終了を表示し、学習への反映は `resume_window_seconds`（初期値120秒）の間保留します。この間に `start_a` 以上へ戻れば元の運転を継続します。保留期間を過ぎて観測が連続していれば履歴を登録し、最初の低電流観測を終了時刻にします。保留中に欠測した場合は、その終了を学習に使いません。電流だけでは、保留期間内に人が開始した別運転と工程内の停止を区別できない場合があります。
- API取得エラー、電流が空欄の行、または通常の観測間隔（`max_gap_seconds`、初期値90秒）を超えた途切れは、低電流の継続を中断します。最終観測が古い間やエラー行の時点では、残り時間を保留します。欠測区間はグラフ上の空白として扱い、電流パターンや高電流の継続時間の計算に加えません。
- 途切れの直前と直後の正常な観測がともに `start_a` 以上で、その間隔が `bridge_gap_seconds` 以下（初期値150秒）かつ `end_seconds` 未満なら、同じ運転として予測を再開できます。60秒間隔では、通常1回の測定抜けを許容します。`bridge_gap_seconds = 0` でこの復帰判定を無効にできます。
- 学習には、開始直前の正常な観測と、低電流の連続による終了確定が必要です。途中の途切れがすべて上記の復帰条件を満たした運転も学習に使います。条件を満たさない途切れがあった運転は予測を保留し、終了が確認できても履歴や学習に採用しません。
- 電流の推移による予測は、開始から2分以上の観測を要します。開始から共通の60秒境界までを比較し、全体・直近5分・経過時間を3等分した区間の平均を、正常に観測できた秒数で重み付けします。欠測区間は積算から外し、各区間で75%以上の時間を観測できた場合に比較します。前後が20秒程度の観測で挟まれた35秒を超える間隔も、行のない欠測として予測の計算から外します。
- 電流で比較できないときも、開始を確認でき、経過時間より長い確定履歴があれば、残り時間の中央値を「過去の運転時間からの目安」として広い範囲で表示します。履歴0件や、すべての確定履歴より長く続いた場合は概算を表示しません。
- 概算や欠測を含む比較の信頼度は「低」です。欠測のない比較では履歴件数・観測時間・電流パターンの距離・残り時間のばらつきに応じて「中」または「高」を表示します。推定範囲と信頼度は目安です。画面の履歴は直近20件まで表示します。

起動・停止・再起動とログ確認は次のコマンドを使います。

```bash
systemctl --user start switchbot-washer-dashboard.service
systemctl --user stop switchbot-washer-dashboard.service
systemctl --user restart switchbot-washer-dashboard.service
journalctl --user -u switchbot-washer-dashboard.service -n 50 --no-pager
```

チェックアウト中のブランチの追跡先を設定済みの場合は、次の手順で更新します。

```bash
cd "$HOME/switchbot-washer-monitor"
git pull --ff-only &&
  .venv/bin/python -m pip install -r requirements-dashboard.txt &&
  .venv/bin/python -m unittest discover -s tests -v &&
  .venv/bin/python -m unittest discover -s tests_dashboard -v &&
  install -m 644 deploy/switchbot-washer-dashboard.service "$HOME/.config/systemd/user/" &&
  systemctl --user daemon-reload &&
  systemctl --user restart switchbot-washer-dashboard.service
```

### 読み取り専用API

`GET /api/status` はJSONを返します。`state` は `off`、`ready`、`running`、`ending`、`finished`、`no_data`、`stale` のいずれかです。`remaining_minutes` は整数分、`remaining_range_minutes` は [下限分, 上限分]、`predicted_end_at` は日本時間のISO 8601形式です。`prediction_method` は電流比較なら `waveform`、履歴時間による概算なら `duration` です。`prediction_reason` は概算への切替や予測保留の理由です（`collecting_initial`、`no_history`、`no_comparable_history`、`missing_current`、`unverified_start`、`latest_unavailable` のいずれか。理由がなければ `null`）。予測値がない場合は各フィールドが `null` になり、`prediction_status` が `pending` または `unavailable` になります。`confidence` は `low`、`medium`、`high` または `null` です。`last_acquired_at` は電流値を正常に取得した最後の時刻です。

### 過去データで予測精度を検証する

```bash
cd "$HOME/switchbot-washer-monitor"
.venv/bin/python -m washer_dashboard backtest
```

各運転について、その運転の開始前に学習が確定した履歴だけを使い、開始から20秒ごとの時点を再現します。評価時点数、予測を表示できた回数、方式別の回数、平均絶対誤差（分）、実際の残り時間が推定範囲に収まった割合をJSONで出力します。予測できなかった時点は評価時点数に含め、誤差と範囲の集計から除きます。
