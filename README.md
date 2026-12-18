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

家庭内LANから洗濯機の状態や終了予測を確認できます。収集サービスが書き出す `data/washer_YYYY-MM-DD.csv` を読み取り、約20秒ごとに再解析します。通常の収集中は最新CSVへの追記分だけを読み、書き込み途中のレコードは次回に読みます。画面も20秒ごとに更新します。再起動時はCSVから状態と履歴を復元します。通知はSwitchBotアプリで確認してください。

### Raspberry Piへの導入

既存の収集サービスを設定済みのユーザーで実行します。β版は `main` に取り込み済みです。初回導入では `main` を使用してください。

```bash
cd "$HOME/switchbot-washer-monitor"
git switch main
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

`config.ini` の既存の `[monitor]` を使って読み取り対象を選びます。次の `[dashboard]` は省略可能です。値を変更した場合はダッシュボードを再起動します。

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
min_training_seconds = 300
long_run_seconds = 3600
prediction_method = hybrid
```

- 運転開始前は、0 Aを電源OFF、0 A超で `start_a` 未満を準備中と判定します。`start_a` 以上の最初の観測を運転開始とします。
- 運転中に `end_a` 以下を観測すると終了候補になります。低電流が `end_seconds` 以上続くと終了を表示します。その後 `resume_window_seconds`（初期値120秒）の間に `start_a` 以上へ戻れば同じ運転を継続します。欠測せず保留を過ぎた時点で学習に反映し、最初の低電流観測を終了時刻として記録します。保留中に欠測した終了は学習に使いません。`resume_window_seconds = 0` で保留を無効にできます。
- API取得エラー、電流が空欄の行、または通常の観測間隔（`max_gap_seconds`、初期値90秒）を超えた途切れは、低電流の継続を中断します。最終観測が古い間やエラー行の時点では、残り時間を保留します。欠測区間はグラフ上の空白として扱い、電流パターンや高電流の継続時間の計算に加えません。
- 途切れの直前と直後の正常な観測がともに `start_a` 以上で、その間隔が `bridge_gap_seconds` 以下（初期値150秒）かつ `end_seconds` 未満なら、同じ運転として予測を再開できます。60秒間隔では、通常1回の測定抜けを許容します。`bridge_gap_seconds = 0` でこの復帰判定を無効にできます。
- 学習には開始前の正常観測と終了確定が必要です。上記の復帰条件を満たす欠測は許容します。開始を確認できない運転や途切れを安全に連結できない運転の扱いは従来どおりです。
- 終了が確定した運転は次の解析時に反映します。初期設定では `min_training_seconds`（300秒）未満の運転を、理由「閾値未満」付きで履歴に残し、学習から除外します。この閾値は運転状態の判定に使いません。対象外となった理由から運転の種類や誤検知かどうかは判断できません。
- 確定済みの学習対象は `long_run_seconds`（3600秒）以上を長時間に分類します。運転中は確認した経過時間、電流履歴、高負荷割合、負荷変化の繰り返しを比較します。双方に十分な比較例があり、類似度に差があるときだけ分類を予測に使います。工程の特徴は負荷変化から推定する指標です。
- 開始直後は経過時間を超える履歴の中央値を使い、2分後からPi版の時間加重プロファイルで比較します。5分後からは60秒枠で電流と高負荷割合を比較し、類似性、経過時間、候補数に応じて波形を反映します。前後が約20秒間隔で挟まれた35秒超の空白は、エラー行がなくても欠測として波形計算から外します。候補不足や欠測時は信頼度を低くし、全学習運転時間を超えると予測を保留します。
- `prediction_method` は初期値の `hybrid` のほか、`classified`（パターン別の波形比較）、`survival_median`（経過時間で絞った運転時間の中央値）を選べます。Pi上で実測CSVを比較した結果に応じて設定を変更できます。設定の反映にはダッシュボードの再起動が必要です。
- 画面の「予測・学習の詳細」で件数、除外理由、方式、類似運転件数、直近の学習対象1件のバックテスト（60秒評価）、最終解析時刻を確認できます。履歴は直近20件です。
- ダッシュボードの約20秒ごとの解析で実運転中に出した予測は `state/predictions.sqlite3` の `predictions` テーブルに保存します。機器ID・運転開始時刻・参照した観測時刻で重複を防ぎます。終了確定後に実終了時刻と「予測終了時刻 − 実終了時刻」の分差を追記します。終了が確定できない記録は未確定のまま残ります。ブラウザーを閉じていても記録されます。

起動・停止・再起動とログ確認は次のコマンドを使います。

```bash
systemctl --user start switchbot-washer-dashboard.service
systemctl --user stop switchbot-washer-dashboard.service
systemctl --user restart switchbot-washer-dashboard.service
journalctl --user -u switchbot-washer-dashboard.service -n 50 --no-pager
```

### 既存のRaspberry Piで改善版を確認する

手元の変更がないことを `git status --short` で確認してから実行します。現在のブランチ名とコミットIDは、戻すときのために控えてください。PRマージ後に適用する場合は下記のブランチを `main` に読み替えます。設定とCSVは既存のものを使用します。

```bash
cd "$HOME/switchbot-washer-monitor"
git status --short
git branch --show-current
git rev-parse HEAD
git fetch origin feature/remaining-time-accuracy:refs/remotes/origin/feature/remaining-time-accuracy &&
  git switch --guess feature/remaining-time-accuracy &&
  git merge --ff-only origin/feature/remaining-time-accuracy &&
  .venv/bin/python -m unittest discover -s tests -v &&
  .venv/bin/python -m unittest discover -s tests_dashboard -v &&
  .venv/bin/python -m washer_dashboard backtest --step-seconds 20 > "$HOME/washer-backtest.json" &&
  systemctl --user restart switchbot-washer-dashboard.service
```

`git switch feature/remaining-time-accuracy` が初回にローカルブランチを作れない場合は `git switch -c feature/remaining-time-accuracy --track origin/feature/remaining-time-accuracy` で作成してからテストを実行します。収集サービスは再起動不要です。

改善版の確認前にいたブランチへ戻るには、切り替え後に別のブランチへ移動していない状態で次を実行します。別のブランチへ移動した場合は控えたブランチ名またはコミットIDを指定してください。

```bash
cd "$HOME/switchbot-washer-monitor"
git switch - &&
  systemctl --user restart switchbot-washer-dashboard.service
```

### 読み取り専用API

`GET /api/status` はJSONを返します。`state` は `off`、`ready`、`running`、`ending`、`finished`、`no_data`、`stale` のいずれかです。`remaining_minutes` は整数分、`remaining_range_minutes` は [下限分, 上限分]、`predicted_end_at` は日本時間のISO 8601形式です。予測値がない場合は各フィールドが `null` になり、`prediction_status` が `pending` または `unavailable` になります。`confidence` は `low`、`medium`、`high` または `null` です。`last_acquired_at` は電流値を正常に取得した最後の時刻です。`prediction_method` はPi版と互換の `duration` または `waveform`、`prediction_variant` は詳細方式、`prediction_reason` は概算や保留の理由です。

### 過去データで予測精度を検証する

```bash
cd "$HOME/switchbot-washer-monitor"
.venv/bin/python -m washer_dashboard backtest --step-seconds 20 > "$HOME/washer-backtest.json"
```

各運転の開始より前に再開保留が終わり、学習可能になった運転だけを使います。全方式でCSVから復元した同じ運転・稼働状態・評価時刻・観測済みの波形を使います。終了表示中の再開待ちやデータ更新待ちも評価時点数に含め、予測は保留します。`pi_baseline` はPi稼働版 `d2cce2a` の予測式、`short_filtered` は同じ式で短時間履歴を除外した比較です。`legacy` は旧mainの予測式です。

JSONには全体・運転群別・開始5/10/20/30分・終了1秒前の件数と誤差、予測可能率、範囲包含率・平均幅を出力します。終了前に途切れがあれば、その時点の予測は保留します。`common_predictions` は全方式が予測できた同じ時点での比較です。目標付きの時点では予測不能を含む全評価時点を分母にして達成率を出します。`end_time_jump_max_minutes` と `end_time_jump_median_minutes` は連続した評価時点の終了予定時刻の変動です。過去に出力した未来履歴込みのバックテストと数値を直接比較せず、同じJSON内の `pi_baseline` と比較します。`paired_with_pi_baseline` はPi版と各方式の両方が予測した時点に限定した比較です。


### 終了前工程による補正を検証する

`[dashboard]` の `prediction_method = spin_adjusted` で類似工程による補正を試せます。既定値は `hybrid` です。`spin_90s` は比較用で、停止候補の類似例がない場合だけ、最初の低電流観測から90秒を仮定し、検出と表示までに経過した時間を差し引きます。設定変更時はダッシュボードだけを再起動します。

- 運転中に低負荷から電流が上がった時点を開始候補とします。高負荷の継続時間と電流の平均・中央値・分散、加速ピークを確認し、高速脱水候補へ進めます。さらに低電流が続くと停止候補になります。20秒と60秒の観測は経過秒数で扱います。低電流を挟んだ短いモーター動作と、継続した負荷の復帰を区別します。
- 補正には、過去の正常終了履歴の類似工程と、同じ工程経過時点の残り時間を使います。5分未満の除外設定を維持し、開始・高速脱水候補では少なくとも2件の類似工程を必要とします。停止候補では1件から比較し、少数例の信頼度は「低」です。長時間に達した運転には長時間の履歴だけを使います。比較できない場合や欠測時は従来の履歴予測に戻ります。低負荷が長引くか別の負荷に移れば候補を解除し、必要なら予測残り時間が増えます。
- 工程表示は電流に基づく推定です。残り0分の場合も、終了表示と運転の確定は既存の稼働判定および再開猶予に従います。

バックテストは従来と同じコマンドで実行できます。標準出力をJSONに保存し、`methods` の `remaining_20m`、`remaining_10m`、`remaining_5m`、`remaining_3m`、`remaining_1m` を確認します。`normal_` と `long_` が付いたキーは運転群別です。目標誤差内の割合は予測不能も含めた評価時点が分母で、過大・過小予測率は予測が出た時点が分母です。`paired_with_pi_baseline` の `end_checkpoints` は、Pi版と比較対象の両方が予測できた時点での比較です。

`spin_detection` は全運転波形の遷移、検出遅延、代理ラベルから外れた検出、その後の復帰を出力します。代理ラベルは終了付近の最後の持続高負荷と低電流への移行から事後に作ります。機器が表示する工程は使っていないため、真の工程開始・停止や誤検出を確定できる指標ではありません。代理ラベルを作れない運転は別に計数します。`last_15m_jump_max_minutes` は終了前15分間の終了予定時刻の最大変動です。

#### 停止検出の診断と閾値比較

Pi Connectの端末で、通常・長時間運転の終了10・5・3・1分前の精度、停止候補の検出状況、運転別の遅延を表で確認できます。

```bash
.venv/bin/python -m washer_dashboard backtest --step-seconds 20 --format table
```

243通りを比較する場合は、表または詳細JSONを出力します。表では1分前の指標を各組み合わせの行にまとめます。JSONには各組み合わせの通常・長時間別と運転別の10・5・3・1分前MAE、±1分以内の件数・割合、予測可能率、検出・復帰の詳細を収録します。短時間運転は通常・長時間の集計と閾値比較から除外します。閾値の比較結果は運用設定へ自動反映されません。

```bash
.venv/bin/python -m washer_dashboard backtest --spin-sweep --format table | less -S
.venv/bin/python -m washer_dashboard backtest --spin-sweep > "$HOME/washer-spin-sweep.json"
```

- 比較用の `spin_simple` は、0.9 A以上が120秒続いた後の0.2 A以下の初回観測で、停止候補から120秒後を予測終了時刻とします。従来の20秒確認・90秒予測は `spin_simple_legacy` として比較できます。通信断や欠測は連続性を切ります。短い再上昇を許容し、高負荷が60秒継続すると候補を解除します。この確認時間は既存の終了確定に影響しません。
- `spin_learned` も比較専用です。120秒の高負荷を確認してから、最初の高電流観測を起点として比較します。完了済み運転の開始時刻・停止時刻・持続時間・平均電流・分散・加速ピーク・停止後の時間を抽出し、過去の工程の同じ経過時点までの電流を比較します。開始経過時間や波形が近い履歴が2件に満たない場合や、残り時間のばらつきが大きい場合は `hybrid` に戻します。停止補正にも履歴との一致を求めます。運転が長時間域に入ったら長時間の履歴と照合します。
- 通常のJSONでも `folds[].spin_detection.stop.miss_reasons` と `folds[].spin_simple_detection` を確認できます。旧方式では、開始の前段条件、120秒の高負荷継続、電流の統計条件、0.18 A以下の40秒継続、欠測を個別に記録します。`first_reference_low_at_recorded_end` の場合、終了前評価には停止の根拠となる最初の低電流観測がまだありません。`through_confirmation` は終了確認の観測まで含めた別集計で、終了前の精度には使いません。
- 停止検出率は事後の代理ラベルを付けられた運転が分母です。全閾値で同じ代理ラベルを使い、候補の低電流起点が基準時刻の±90秒内なら一致とします。検出遅延は判定時刻と基準時刻の差で、負の値は基準より早い検出です。未検出理由は該当区間の不成立条件であり、複数の条件が含まれる場合があります。代理ラベルがない運転は別に数えます。


`spin_duration_by_cohort` には通常・長時間別の工程時間の分布と運転別の抽出値を出力します。`forecast_risk_by_cohort` と各運転の `forecast_risk` は、実際には5分以上残っている時点の「残り2分以下」表示と、基準外候補の補正中または補正の切り替えに伴う最大変動を集計します。検出から復帰までの時間と復帰理由は `off_reference_events` で確認できます。精度指標の `within_1m_rate_all_observations` は予測不能を含む全対象を分母、`within_1m_rate_predictions` は予測可能時点を分母にします。

#### 高速脱水中と停止後を統合した比較

`spin_combined`、`spin_combined_60`、`spin_combined_90` はバックテスト専用です。通常時は `hybrid` を返します。高負荷の継続確認（標準120秒、試験60・90秒）の後、最初の高電流観測を起点に類似工程を照合し、残り時間の中央値と範囲を計算します。停止前の補正値には3分の下限を設けます。

- 運転開始からの経過、観測された高負荷の持続時間、時間加重した平均・分散、ピーク、直前の低負荷時間を照合します。過去の基準に近い途中脱水がある場合や、終了までの時間の分布が広い場合は補正しません。
- 停止時は120秒の高負荷と類似履歴を再確認し、条件が合えば最初の低電流観測から120秒後を終了予定とします。高速脱水中に補正できなかった場合でも、停止後に複数の履歴が一致すれば補正できます。
- 停止後の短い再上昇は許容し、0.30 Aを超える負荷が40秒続くか、停止から180秒に達すると補正を解除します。旧方式の停止保持は240秒超を次の観測で評価していたため、低～中負荷への復帰が長く残る場合がありました。
- `spin_duration_by_cohort` は600秒を超える高負荷を要確認とし、隣接120秒区間の平均電流に持続的な段差がある場合はその時点を出力します。600秒を超える区間は通常運転の候補から外します。電流が高いまま複数工程が続く場合の境界は、電流だけでは確定できません。

`folds[].combined_corrections` に運転別の補正開始、停止予測への切替、解除の時刻と理由、補正前後の残り時間を出力します。`combined_by_cohort` は代理ラベルの基準外で補正した回数と予測復帰までの時間を集計します。表形式には60・90・120秒方式を並べ、目標の評価には各方式のMAEと全対象を分母にした±1分の達成件数を使います。記録上の運転終了で補正が終わった場合は、誤認後の復帰に数えません。


### 運転時間中央値＋最終脱水補正（比較試験用）

`[dashboard]` の `prediction_method = spin_practical_median` は、現在の経過時間より長く運転した過去履歴の中央値を通常時の基礎予測とします。開始時刻より前に確定した学習対象だけを参照します。最終脱水の検出・途中脱水との区別・高速脱水時間による補正・負荷再開時の解除は `spin_practical` と共通です。新方式は停止候補の観測時刻から30秒を終了予測とし、秒単位で表示します。従来方式の120秒補正は変更しません。実際の終了判定には干渉しません。最終脱水は電流に基づく推定であり、十分な履歴がない場合や欠測等では検出・補正を保留することがあります。

実測データで従来方式と比較してから設定を変更してください。既定方式および既存の設定は変更していません。
