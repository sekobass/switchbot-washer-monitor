"""ダッシュボードの起動と実測CSVによる交差検証。"""

import argparse
import configparser
import json
import logging

from .backtest import compare
from .model import ROOT, CsvHistory, load_settings
from .spin_eval import format_table


def main():
    parser = argparse.ArgumentParser(description="SwitchBot 洗濯機ダッシュボード")
    parser.add_argument("command", choices=("serve", "backtest"))
    parser.add_argument("--step-seconds", type=int, default=20, help="バックテスト評価間隔")
    parser.add_argument("--format", choices=("json", "table"), default="json",
                        help="バックテスト結果の形式")
    parser.add_argument("--spin-sweep", action="store_true", help="停止閾値243通りを比較する")
    args = parser.parse_args()
    if args.command != "backtest" and (args.spin_sweep or args.format != "json"):
        parser.error("--spin-sweep と --format はバックテスト専用です")
    if args.step_seconds <= 0:
        parser.error("--step-seconds は正の整数で指定してください")
    try:
        device_id, rules, host, port = load_settings(ROOT / "config.ini")
    except (OSError, ValueError, configparser.Error, KeyError):
        parser.exit(2, "config.ini の [monitor] と [dashboard] を確認してください\n")

    history = CsvHistory(ROOT / "data", device_id, rules)
    if args.command == "backtest":
        try:
            runs = history.refresh().runs
        except (OSError, ValueError):
            parser.exit(1, "収集CSVを読み取れません\n")
        report = compare(runs, rules, step=args.step_seconds, sweep_spin=args.spin_sweep)
        print(format_table(report) if args.format == "table"
              else json.dumps(report, ensure_ascii=False, indent=2))
        return

    from threading import Event, Thread

    from waitress import serve
    from .journal import PredictionJournal
    from .model import UPDATE_SECONDS
    from .web import create_app

    logging.basicConfig(level=logging.INFO)
    app = create_app(history, journal=PredictionJournal(ROOT / "state" / "predictions.sqlite3", device_id))
    stop = Event()

    def refresh_predictions():
        while not stop.is_set():
            app.extensions["washer_status"]()
            stop.wait(UPDATE_SECONDS)

    worker = Thread(target=refresh_predictions, daemon=True)
    worker.start()
    try:
        serve(app, host=host, port=port, threads=2)
    finally:
        stop.set()
        worker.join()


if __name__ == "__main__":
    main()
