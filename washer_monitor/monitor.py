"""定周期の取得、再試行、停止処理。"""

import logging
import math
import sqlite3
import time
from datetime import datetime

from .api import ApiError
from .storage import JST, read_measurements

log = logging.getLogger(__name__)


def run(client, store, device_id, interval, stop, *, clock=time.monotonic,
        now=lambda: datetime.now(JST)):
    next_slot = clock()
    failures = 0
    while not stop.is_set():
        if stop.wait(max(0, next_slot - clock())):
            break
        delay = 0
        for attempt in (1, 2):
            if stop.is_set():
                return
            row = {"device_id": device_id}
            retry = False
            try:
                row.update(read_measurements(client.status(device_id)), result="ok")
                if failures or attempt == 2:
                    log.info("データ取得が復旧しました")
                failures = 0
                delay = 0
            except ApiError as error:
                failures += 1
                log.warning("データ取得失敗（試行 %d） %s", attempt, error.code)
                row.update(result="error", error_code=error.code)
                retry = error.transient and attempt == 1 and failures == 1
                delay = max(error.cooldown, min(900, 10 * 2 ** min(failures - 1, 7)))
                if not error.transient and not error.cooldown:
                    delay = 900
            except (OSError, sqlite3.Error):
                row.update(result="error", error_code="local_budget_storage_error")
                log.error("API利用回数の記録に失敗しました")
                delay = 60
            try:
                store.append(now(), row)
            except (OSError, ValueError):
                log.error("CSVへの保存に失敗しました。保存先の権限・空き容量・ヘッダーを確認してください")
            if not retry:
                break
            if stop.wait(10):
                break

        current = clock()
        next_slot += interval
        earliest = current + delay
        if next_slot < earliest:
            next_slot += math.ceil((earliest - next_slot) / interval) * interval
