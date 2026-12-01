"""ダッシュボードの起動と実測CSVによる交差検証。"""

import argparse
import configparser
import json
import logging

from .backtest import leave_one_out
from .model import ROOT, CsvHistory, load_settings


def main():
    parser = argparse.ArgumentParser(description="SwitchBot 洗濯機ダッシュボード")
    parser.add_argument("command", choices=("serve", "backtest"))
    args = parser.parse_args()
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
        print(json.dumps(leave_one_out(runs, rules), ensure_ascii=False, indent=2))
        return

    from waitress import serve
    from .web import create_app

    logging.basicConfig(level=logging.INFO)
    serve(create_app(history), host=host, port=port, threads=2)


if __name__ == "__main__":
    main()
