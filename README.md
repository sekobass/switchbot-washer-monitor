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

一覧でプラグのデバイス名・ID・機種を確認し、`config.ini` の `device_id =` に対象のIDを設定します。間隔を変更する場合は `interval_seconds = 60` の数値を変更します（10〜86400秒）。設定は次の起動時に反映されます。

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

- 60秒間隔の通常取得は24時間で1,440回です。公式上限は1日10,000回で、超過は `Unauthorized` と案内されています。このプログラムは安全側に、同じチェックアウトで直近24時間の送信試行を `state/api.sqlite3` に記録します。一覧取得と再試行も含みます。別のアプリや別のチェックアウトの呼び出しはSwitchBot側の上限に影響します。
- 一時障害では最初の失敗から10秒後に1回再試行します。連続失敗時は再試行までの最低待機時間を指数的に伸ばし、その下限を最大15分に設定します。実際の取得は待機終了後の次の予定時刻に行い、通過した取得時刻は飛ばします。
- HTTP 401/429またはAPI本体の `Unauthorized` を受け取ると少なくとも1時間待ちます。HTTP応答により長い `Retry-After` があれば従います。待機期限は再起動後も有効です。認証不備でも401になり得るため、認証情報と端末時刻も確認してください。
- `communication_error` が続く場合はネットワーク、端末のDNS、SwitchBotアプリでのプラグのオンライン状態を確認します。通信が復旧すれば次の予定された試行から取得を再開します。
- CSV保存失敗時は `logs/monitor.log` を確認し、空き容量・書き込み権限・既存CSVのヘッダー・Excelによるロックを確認します。ログは1 MiBごとに切り替え、過去3世代を保持します。
- 実際の認証情報、設定、データ、ログ、API制限の状態ファイルはローカルに保管します。取得後の分析に必要なCSVは適宜バックアップしてください。
