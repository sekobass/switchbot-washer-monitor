"""家庭内LAN向けの読み取り専用ダッシュボード。"""

import sqlite3
import time
from datetime import datetime
from threading import Lock

from flask import Flask, jsonify, render_template

from .backtest import compare
from .model import JST, UPDATE_SECONDS, iso
from .prediction import exclusion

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


REASON_LABELS = {
    "collecting_initial": "運転を検知しました。開始から2分間の電流データを集めています。",
    "no_history": "まだ終了まで記録できた洗濯がありません。",
    "no_comparable_history": "今の運転と比べられる過去の洗濯がありません。",
    "missing_current": "電流データが途切れ、運転の状況を確認できません。",
    "short_gap_recovered": "一時的な欠測から予測を再開しました。残り時間は参考値です。",
    "unverified_start": "洗濯が始まる前後の電流データを確認できません。",
    "latest_unavailable": "最新の測定データを取得できていません。",
}
METHOD_LABELS = {"waveform": "電流の推移から予測", "duration": "過去の運転時間からの目安"}


def create_app(history, *, journal=None, now=lambda: datetime.now(JST), clock=time.monotonic):
    app = Flask(__name__)
    timeline = history.timeline
    refresh_at = float("-inf")
    data = None
    source_error = False
    evaluated = None
    evaluation = None
    analyzed_at = None
    lock = Lock()

    def status():
        nonlocal timeline, data, refresh_at, source_error, evaluated, evaluation, analyzed_at
        with lock:
            current_time = now()
            if clock() >= refresh_at:
                try:
                    timeline = history.refresh()
                    if tuple(timeline.runs) != evaluated:
                        evaluated = tuple(timeline.runs)
                        eligible = [run for run in evaluated if exclusion(run, timeline.rules) is None]
                        evaluation = (compare(eligible, timeline.rules, step=60,
                                              methods=(timeline.rules.prediction_method,), recent=1)["folds"][0]
                                      if eligible else None)
                    analyzed_at = iso(current_time)
                    source_error = False
                except (OSError, ValueError):
                    app.logger.warning("収集CSVを読み取れません。保存先とファイル形式を確認してください")
                    source_error = True
                data = timeline.status(current_time, source_error=source_error)
                if journal is not None and not source_error:
                    try:
                        journal.update(timeline, data, current_time)
                    except (OSError, sqlite3.Error):
                        app.logger.warning("予測記録を更新できません。保存先と空き容量を確認してください")
                refresh_at = clock() + UPDATE_SECONDS
            data = {**data, "last_analyzed_at": analyzed_at, "recent_backtest": evaluation,
                    "configured_method": timeline.rules.prediction_method}
            if not source_error and timeline.is_stale(current_time) and data["state"] != "stale":
                return {**timeline.status(current_time), "last_analyzed_at": analyzed_at,
                        "recent_backtest": evaluation, "configured_method": timeline.rules.prediction_method}
            return data

    app.extensions["washer_status"] = status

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
            reason_label=REASON_LABELS.get(data["prediction_reason"]),
            method_label=METHOD_LABELS.get(data["prediction_method"]),
            confidence_label=CONFIDENCE_LABELS.get(data["confidence"], "—"),
        )

    @app.get("/api/status")
    def api_status():
        data = status()
        return jsonify({key: value for key, value in data.items()
                        if key not in ("history", "current_series", "max_gap_seconds")})

    return app
