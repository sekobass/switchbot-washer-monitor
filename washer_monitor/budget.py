"""再起動後も有効な、直近24時間のリクエスト上限と待機期限。"""

import sqlite3
import time
from contextlib import closing

from .api import ApiError


class Budget:
    def __init__(self, path, *, limit=10_000, clock=time.time):
        self.path = path
        self.limit = limit
        self.clock = clock
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS calls (at REAL NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS calls_at ON calls (at)")
            db.execute("CREATE TABLE IF NOT EXISTS pause (id INTEGER PRIMARY KEY, until_at REAL)")

    def reserve(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            pause = db.execute("SELECT until_at FROM pause WHERE id = 1").fetchone()
            if pause and pause[0] > now:
                raise ApiError("api_cooldown", cooldown=pause[0] - now)
            db.execute("DELETE FROM calls WHERE at <= ?", (now - 86400,))
            count, oldest = db.execute("SELECT COUNT(*), MIN(at) FROM calls").fetchone()
            if count >= self.limit:
                raise ApiError("local_api_limit", cooldown=oldest + 86400 - now)
            db.execute("INSERT INTO calls VALUES (?)", (now,))

    def suspend(self, seconds):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO pause VALUES (1, ?) ON CONFLICT(id) DO UPDATE "
                "SET until_at = MAX(until_at, excluded.until_at)",
                (self.clock() + seconds,),
            )
