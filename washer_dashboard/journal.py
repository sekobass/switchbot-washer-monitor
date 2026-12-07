"""実運転の予測を収集CSVから分離したSQLiteファイルに残す。"""

import sqlite3
from contextlib import closing

from .model import iso


class PredictionJournal:
    def __init__(self, path, device_id):
        self.path = path
        self.device_id = device_id

    def update(self, timeline, status, now):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS predictions (
                    device_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    sample_at TEXT NOT NULL,
                    predicted_at TEXT NOT NULL,
                    elapsed_seconds INTEGER NOT NULL,
                    remaining_minutes INTEGER NOT NULL,
                    predicted_end_at TEXT NOT NULL,
                    lower_minutes INTEGER NOT NULL,
                    upper_minutes INTEGER NOT NULL,
                    confidence TEXT NOT NULL,
                    method TEXT NOT NULL,
                    training_runs INTEGER NOT NULL,
                    similar_runs INTEGER NOT NULL,
                    actual_end_at TEXT,
                    error_minutes REAL,
                    PRIMARY KEY (device_id, run_id, sample_at)
                )
            """)
            if status["remaining_minutes"] is not None:
                db.execute("""
                    INSERT OR IGNORE INTO predictions VALUES
                    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """, (
                    self.device_id, status["started_at"], iso(timeline.last.at), iso(now),
                    status["elapsed_seconds"], status["remaining_minutes"], status["predicted_end_at"],
                    *status["remaining_range_minutes"], status["confidence"],
                    status["prediction_variant"], status["learned_runs"], status["similar_runs"],
                ))
            pending = {row[0] for row in db.execute(
                "SELECT DISTINCT run_id FROM predictions WHERE device_id = ? AND actual_end_at IS NULL",
                (self.device_id,),
            )}
            for run in reversed(timeline.runs):
                if not pending:
                    break
                run_id = iso(run.start)
                if run_id not in pending:
                    continue
                db.execute("""
                    UPDATE predictions SET actual_end_at = ?,
                      error_minutes = (strftime('%s', predicted_end_at)
                                       - strftime('%s', ?)) / 60.0
                    WHERE device_id = ? AND run_id = ? AND actual_end_at IS NULL
                """, (iso(run.end), iso(run.end), self.device_id, run_id))
                pending.remove(run_id)
