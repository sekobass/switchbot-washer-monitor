"""監視とデバイス一覧の CLI。"""

import argparse
import configparser
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .api import ApiError, SwitchBot
from .budget import Budget
from .monitor import run
from .storage import CsvStore

ROOT = Path(__file__).resolve().parent.parent


@contextmanager
def monitor_lock(path):
    # ロックファイルは残し、OSロックはプロセス終了時にも解放する。
    with path.open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("監視ロックを取得できません。二重起動やファイル権限を確認してください") from None
        yield


def credentials(path):
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() in ("SWITCHBOT_TOKEN", "SWITCHBOT_SECRET"):
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                values[key.strip()] = value
    token, secret = (
        os.environ.get(key, values.get(key, "")) for key in ("SWITCHBOT_TOKEN", "SWITCHBOT_SECRET")
    )
    if not re.fullmatch(r"[!-~]+", token) or not secret or "\n" in secret or "\r" in secret:
        raise ValueError("SWITCHBOT_TOKEN と SWITCHBOT_SECRET の設定を確認してください")
    return token, secret


def settings(path):
    config = configparser.ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8-sig") as stream:
            config.read_file(stream)
        device_id = config["monitor"]["device_id"].strip()
        interval = config.getint("monitor", "interval_seconds", fallback=60)
    except (OSError, ValueError, configparser.Error, KeyError):
        raise ValueError("config.ini の [monitor]、device_id、interval_seconds を確認してください") from None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", device_id) or not 10 <= interval <= 86400:
        raise ValueError("device_id と取得間隔（10〜86400秒）を確認してください")
    return device_id, interval


def main():
    parser = argparse.ArgumentParser(description="SwitchBot 洗濯機データ監視")
    parser.add_argument("command", choices=("devices", "monitor"))
    args = parser.parse_args()
    try:
        token, secret = credentials(ROOT / ".env")
        state_dir = ROOT / "state"
        state_dir.mkdir(exist_ok=True)
        if args.command == "devices":
            client = SwitchBot(token, secret, Budget(state_dir / "api.sqlite3"))
            print("デバイス名\tデバイスID\t機種")
            for item in client.devices():
                device_type = item.get("deviceType") or item.get("remoteType", "")
                print(f"{item.get('deviceName', '')}\t{item.get('deviceId', '')}\t{device_type}")
            return 0

        device_id, interval = settings(ROOT / "config.ini")
        with monitor_lock(state_dir / "monitor.lock"):
            log_dir = ROOT / "logs"
            log_dir.mkdir(exist_ok=True)
            handlers = [
                logging.StreamHandler(),
                RotatingFileHandler(log_dir / "monitor.log", maxBytes=1_048_576,
                                    backupCount=3, encoding="utf-8"),
            ]
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                                handlers=handlers)
            client = SwitchBot(token, secret, Budget(state_dir / "api.sqlite3"))
            stop = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop.set())
            logging.info("監視を開始しました（%d秒間隔）", interval)
            try:
                run(client, CsvStore(ROOT / "data"), device_id, interval, stop)
            finally:
                logging.info("監視を停止しました")
    except ApiError as error:
        print(f"API取得失敗 {error.code}", file=sys.stderr)
        return 1
    except UnicodeError:
        print("設定ファイルをUTF-8で保存してください", file=sys.stderr)
        return 1
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("ファイルにアクセスできません。権限と空き容量を確認してください", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
