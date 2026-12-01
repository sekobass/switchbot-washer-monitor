"""家庭内LAN向けの読み取り専用ダッシュボード。"""

import time
from datetime import datetime
from threading import Lock

from flask import Flask, jsonify, render_template

from .model import JST, UPDATE_SECONDS

STATE_LABELS = {
    "off": "電源OFF",
    "ready": "電源ON・準備中",
    "running": "洗濯中",
    "ending": "終了候補",
    "finished": "洗濯終了",
    "no_data": "データ取得待ち",
    "stale": "データ更新待ち",
}
CONFIDENCE_LABELS = {"low": "低", "medium": "中", "high": "高"}


def create_app(history, *, now=lambda: datetime.now(JST), clock=time.monotonic):
    app = Flask(__name__)
    timeline = history.timeline
    refresh_at = float("-inf")
    data = None
    source_error = False
    lock = Lock()

    def status():
        nonlocal timeline, data, refresh_at, source_error
        with lock:
            current_time = now()
            if clock() >= refresh_at:
                try:
                    timeline = history.refresh()
                    source_error = False
                except (OSError, ValueError):
                    app.logger.warning("収集CSVを読み取れません。保存先とファイル形式を確認してください")
                    source_error = True
                data = timeline.status(current_time, source_error=source_error)
                refresh_at = clock() + UPDATE_SECONDS
            if not source_error and timeline.is_stale(current_time) and data["state"] != "stale":
                return timeline.status(current_time)
            return data

    @app.after_request
    def prevent_stale_cache(response):
        if response.mimetype in ("application/json", "text/html"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def dashboard():
        data = status()
        return render_template(
            "dashboard.html", data=data, update_seconds=UPDATE_SECONDS,
            state_label=STATE_LABELS[data["state"]],
            confidence_label=CONFIDENCE_LABELS.get(data["confidence"], "—"),
        )

    @app.get("/api/status")
    def api_status():
        data = status()
        return jsonify({key: value for key, value in data.items()
                        if key not in ("history", "current_series", "max_gap_seconds")})

    return app
