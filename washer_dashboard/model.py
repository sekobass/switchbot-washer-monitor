"""収集済みの電流から運転履歴を復元し、同じ経過時点の運転を比較する。"""

import configparser
import csv
import math
import re
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from statistics import fmean, median
from typing import Optional

from washer_monitor.storage import JST

ROOT = Path(__file__).resolve().parent.parent
UPDATE_SECONDS = 60


@dataclass(frozen=True)
class Rules:
    start_a: float = 0.5
    end_a: float = 0.12
    end_seconds: int = 300
    max_gap_seconds: int = 90
    stale_seconds: int = 150


def load_settings(path):
    config = configparser.ConfigParser(interpolation=None)
    with path.open(encoding="utf-8-sig") as stream:
        config.read_file(stream)
    device_id = config["monitor"]["device_id"].strip()
    rules = Rules(
        start_a=config.getfloat("dashboard", "start_a", fallback=0.5),
        end_a=config.getfloat("dashboard", "end_a", fallback=0.12),
        end_seconds=config.getint("dashboard", "end_seconds", fallback=300),
        max_gap_seconds=config.getint("dashboard", "max_gap_seconds", fallback=90),
        stale_seconds=config.getint("dashboard", "stale_seconds", fallback=150),
    )
    host = config.get("dashboard", "host", fallback="0.0.0.0")
    port = config.getint("dashboard", "port", fallback=8080)
    if (not device_id or not math.isfinite(rules.start_a)
            or not 0 <= rules.end_a < rules.start_a
            or rules.end_seconds <= 0 or rules.max_gap_seconds < UPDATE_SECONDS
            or rules.stale_seconds < rules.max_gap_seconds or not host or not 1 <= port <= 65535):
        raise ValueError("監視対象、ダッシュボードの閾値・時間・接続設定を確認してください")
    return device_id, rules, host, port


@dataclass(frozen=True)
class Sample:
    at: datetime
    amps: Optional[float]


@dataclass(frozen=True)
class Run:
    start: datetime
    end: datetime
    confirmed: datetime
    samples: tuple

    @property
    def seconds(self):
        return (self.end - self.start).total_seconds()


class Timeline:
    def __init__(self, rules):
        self.rules = rules
        self.last = None
        self.last_good = None
        self.state = "no_data"
        self.samples = []
        self.low_since = None
        self.clean = False
        self.runs = []

    def fork(self):
        timeline = copy(self)
        timeline.samples = self.samples.copy()
        timeline.runs = self.runs.copy()
        return timeline

    def feed(self, sample):
        previous = self.last
        if previous and sample.at < previous.at:
            return
        self.last = sample
        continuous = (previous is not None and previous.amps is not None
                      and (sample.at - previous.at).total_seconds() <= self.rules.max_gap_seconds)
        if not continuous or sample.amps is None:
            self.low_since = None
            self.clean = False
        if sample.amps is None:
            self.state = "no_data"
            if self.samples:
                self.samples.append(sample)
            return

        self.last_good = sample
        amps = sample.amps
        if not self.samples:
            if amps >= self.rules.start_a:
                self.samples = [sample]
                self.clean = continuous and previous.amps < self.rules.start_a
                self.state = "running"
            else:
                self.state = "off" if amps == 0 else "ready"
            return

        self.samples.append(sample)
        self.state = "running"
        if amps > self.rules.end_a:
            self.low_since = None
            return
        if self.low_since is None:
            self.low_since = sample.at
        self.state = "ending"
        if (sample.at - self.low_since).total_seconds() >= self.rules.end_seconds:
            if self.clean:
                self.runs.append(Run(
                    self.samples[0].at, self.low_since, sample.at,
                    tuple(item for item in self.samples if item.at < self.low_since),
                ))
            self.samples = []
            self.low_since = None
            self.state = "finished"

    def is_stale(self, now):
        return self.last is not None and not (
            0 <= (now - self.last.at).total_seconds() <= self.rules.stale_seconds
        )

    def status(self, now, *, source_error=False):
        last = self.last
        if source_error or last is None:
            state = "no_data"
        elif self.is_stale(now):
            state = "stale"
        else:
            state = self.state

        start = self.samples[0].at if self.samples else None
        elapsed = max(0, int((now - start).total_seconds())) if start else None
        estimate = None
        if state in ("running", "ending") and self.clean:
            estimate = predict(self.samples, self.runs, self.rules, elapsed=elapsed)
        recent = self.runs[-20:]
        return {
            "state": state,
            "remaining_minutes": estimate.minutes if estimate else None,
            "remaining_range_minutes": [estimate.lower, estimate.upper] if estimate else None,
            "predicted_end_at": iso(now + timedelta(minutes=estimate.minutes)) if estimate else None,
            "prediction_status": ("estimated" if estimate else
                                  "pending" if state in ("running", "ending") and elapsed < 120 else
                                  "unavailable"),
            "confidence": estimate.confidence if estimate else None,
            "started_at": iso(start),
            "elapsed_minutes": elapsed // 60 if elapsed is not None else None,
            "current_a": last.amps if last and state not in ("stale", "no_data") else None,
            "last_acquired_at": iso(self.last_good.at) if self.last_good else None,
            "learned_runs": len(self.runs),
            "history": [{"started_at": iso(run.start), "ended_at": iso(run.end),
                         "duration_minutes": round(run.seconds / 60, 1)}
                        for run in reversed(recent)],
            "current_series": [[iso(item.at), item.amps] for item in self.samples],
            "max_gap_seconds": self.rules.max_gap_seconds,
        }


def iso(value):
    return value.astimezone(JST).isoformat(timespec="seconds") if value else None


def read_csv(path, device_id):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"timestamp_jst", "device_id", "result", "current_a"} <= set(reader.fieldnames or ()):
            raise ValueError("CSVヘッダーを読み取れません")
        for row in reader:
            if row["device_id"] != device_id:
                continue
            try:
                at = datetime.fromisoformat(row["timestamp_jst"])
                if at.utcoffset() is None:
                    continue
            except (TypeError, ValueError):
                continue
            amps = None
            if row["result"] == "ok":
                try:
                    value = float(row["current_a"])
                    if math.isfinite(value) and value >= 0:
                        amps = value
                except (TypeError, ValueError):
                    pass
            yield Sample(at, amps)


class CsvHistory:
    """最新日を再読込し、変更のない過去ファイルの解析結果を再利用する。"""

    def __init__(self, directory, device_id, rules):
        self.directory = directory
        self.device_id = device_id
        self.rules = rules
        self.prefix = ()
        self.checkpoint = Timeline(rules)
        self.signature = None
        self.timeline = self.checkpoint

    def refresh(self):
        files = []
        for path in sorted(self.directory.glob("washer_*.csv")):
            if path.is_file() and re.fullmatch(r"washer_\d{4}-\d{2}-\d{2}\.csv", path.name):
                info = path.stat()
                files.append((path, info.st_ino, info.st_size, info.st_mtime_ns))
        signature = tuple(files)
        if signature == self.signature:
            return self.timeline

        prefix = signature[:-1]
        if prefix[:len(self.prefix)] == self.prefix:
            checkpoint = self.checkpoint.fork()
            pending = prefix[len(self.prefix):]
        else:
            checkpoint = Timeline(self.rules)
            pending = prefix
        self._apply(checkpoint, pending)
        timeline = checkpoint.fork()
        self._apply(timeline, signature[-1:])
        self.prefix, self.checkpoint = prefix, checkpoint
        self.signature, self.timeline = signature, timeline
        return timeline

    def _apply(self, timeline, files):
        for path, *_ in files:
            for sample in read_csv(path, self.device_id):
                timeline.feed(sample)


@dataclass(frozen=True)
class Estimate:
    minutes: int
    lower: int
    upper: int
    confidence: str


def profile(samples, rules):
    """序盤からの推移と直近5分を同じ経過時点で比較する。"""
    currents = [sample.amps for sample in samples]
    scale = rules.start_a
    high_seconds = sum(
        (right.at - left.at).total_seconds()
        for left, right in zip(samples, samples[1:])
        if left.amps >= scale
    )
    elapsed = (samples[-1].at - samples[0].at).total_seconds()
    recent = [sample.amps for sample in samples
              if (samples[-1].at - sample.at).total_seconds() <= 300]
    stride = max(1, len(currents) // 3)
    sections = (currents[:stride], currents[stride:2 * stride], currents[2 * stride:])
    return (
        fmean(currents) / scale,
        (max(currents) - min(currents)) / scale,
        high_seconds / max(elapsed, 1),
        fmean(recent) / scale,
        *(fmean(section) / scale for section in sections),
    )


def predict(samples, runs, rules, *, elapsed=None):
    if len(samples) < 3 or any(sample.amps is None for sample in samples):
        return None
    observed = (samples[-1].at - samples[0].at).total_seconds()
    elapsed = max(observed, elapsed) if elapsed is not None else observed
    if observed < 120:
        return None
    current = profile(samples, rules)
    candidates = []
    for run in runs:
        if run.seconds <= elapsed:
            continue
        prefix = tuple(item for item in run.samples
                       if (item.at - run.start).total_seconds() <= observed)
        if len(prefix) < 3:
            continue
        distance = fmean(abs(a - b) for a, b in zip(current, profile(prefix, rules)))
        candidates.append((distance, (run.seconds - elapsed) / 60))
    if not candidates:
        return None

    closest = sorted(candidates)[:5]
    weights = [1 / (0.15 + distance) for distance, _ in closest]
    point = sum(weight * item[1] for weight, item in zip(weights, closest)) / sum(weights)
    remaining = [item[1] for item in closest]
    confidence = "low"
    margin = max(10, math.ceil(point * 0.4))
    if len(closest) >= 3 and observed >= 300 and median(item[0] for item in closest) <= 0.5:
        confidence = "medium"
        margin = max(5, math.ceil(point * 0.2))
        if len(closest) == 5 and max(remaining) - min(remaining) <= 8 and closest[-1][0] <= 0.25:
            confidence = "high"
            margin = 3
    return Estimate(max(1, round(point)), max(1, math.floor(min(remaining) - margin)),
                    math.ceil(max(remaining) + margin), confidence)
