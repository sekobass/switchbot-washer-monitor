"""収集済みの電流から運転履歴を復元し、同じ経過時点の運転を比較する。"""

import configparser
import csv
import math
import re
from copy import copy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from statistics import fmean, median
from typing import Optional

from washer_monitor.storage import JST

ROOT = Path(__file__).resolve().parent.parent
UPDATE_SECONDS = 20
COMPARISON_SECONDS = 60


@dataclass(frozen=True)
class Rules:
    start_a: float = 0.5
    end_a: float = 0.12
    end_seconds: int = 300
    max_gap_seconds: int = 90
    stale_seconds: int = 150
    bridge_gap_seconds: int = 150
    resume_window_seconds: int = 120
    min_training_seconds: int = 300
    long_run_seconds: int = 3600
    prediction_method: str = "hybrid"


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
        bridge_gap_seconds=config.getint("dashboard", "bridge_gap_seconds", fallback=150),
        resume_window_seconds=config.getint("dashboard", "resume_window_seconds", fallback=120),
        min_training_seconds=config.getint("dashboard", "min_training_seconds", fallback=300),
        long_run_seconds=config.getint("dashboard", "long_run_seconds", fallback=3600),
        prediction_method=config.get("dashboard", "prediction_method", fallback="hybrid"),
    )
    host = config.get("dashboard", "host", fallback="0.0.0.0")
    port = config.getint("dashboard", "port", fallback=8080)
    if (not device_id or not math.isfinite(rules.start_a)
            or not 0 <= rules.end_a < rules.start_a
            or rules.end_seconds <= 0 or rules.max_gap_seconds < COMPARISON_SECONDS
            or rules.bridge_gap_seconds < 0 or rules.resume_window_seconds < 0
            or not 0 <= rules.min_training_seconds < rules.long_run_seconds
            or rules.prediction_method not in ("hybrid", "classified", "survival_median", "spin_adjusted", "spin_90s", "spin_practical", "spin_practical_median")
            or rules.stale_seconds < rules.max_gap_seconds or not host or not 1 <= port <= 65535):
        raise ValueError("監視対象、ダッシュボードの閾値・時間・接続設定を確認してください")
    return device_id, rules, host, port


@dataclass(frozen=True)
class Sample:
    at: datetime
    amps: Optional[float]
    acquisition_failed: bool = False


@dataclass(frozen=True, eq=False)
class Run:
    start: datetime
    end: datetime
    confirmed: datetime
    samples: tuple
    has_gap: bool
    learned_at: Optional[datetime] = None
    end_sample: Optional[Sample] = None
    confirmation_samples: tuple = ()

    @property
    def available_at(self):
        return self.learned_at or self.confirmed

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
        self.start_verified = False
        self.verified_run = False
        self.forecast_continuous = False
        self.confirmed_at = None
        self.has_gap = False
        self.runs = []
        # Operational completion is independent of training eligibility.
        self.last_completion = None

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
        if (not continuous or sample.amps is None) and self.confirmed_at is None:
            self.low_since = None
        if sample.amps is None:
            self.state = "no_data"
            if self.samples:
                self.samples.append(sample)
            return

        amps = sample.amps
        if self.confirmed_at is not None:
            since_confirmation = (sample.at - self.confirmed_at).total_seconds()
            within_window = since_confirmation <= self.rules.resume_window_seconds
            if not continuous:
                self.verified_run = False
                self.forecast_continuous = False
            if within_window and amps >= self.rules.start_a:
                self.confirmed_at = self.low_since = None
            elif not continuous and within_window:
                self.confirmed_at = self.low_since = None
            elif continuous and since_confirmation < self.rules.resume_window_seconds:
                self.samples.append(sample)
                self.last_good = sample
                self.state = "finished"
                return
            else:
                self.finalize(sample.at)
        if self.samples and not continuous:
            gap = (sample.at - self.last_good.at).total_seconds()
            bridged = (
                0 < gap <= self.rules.bridge_gap_seconds
                and gap < self.rules.end_seconds
                and min(self.last_good.amps, amps) >= self.rules.start_a
            )
            # A short gap bracketed by active current may resume prediction,
            # without admitting the run into the stricter training history.
            forecast_bridge = (
                0 < gap <= min(self.rules.max_gap_seconds, self.rules.bridge_gap_seconds)
                and gap < self.rules.end_seconds
                and min(self.last_good.amps, amps) > self.rules.end_a
            )
            self.has_gap = True
            self.forecast_continuous = self.forecast_continuous and (bridged or forecast_bridge)
            self.verified_run = self.verified_run and bridged
        self.last_good = sample
        if not self.samples:
            if amps >= self.rules.start_a:
                self.samples = [sample]
                self.start_verified = self.verified_run = continuous
                self.forecast_continuous = continuous
                self.has_gap = False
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
            self.confirmed_at = sample.at
            self.state = "finished"
            if not self.rules.resume_window_seconds:
                self.finalize(sample.at)

    def finalize(self, learned_at):
        self.last_completion = (
            self.low_since,
            round((self.low_since - self.samples[0].at).total_seconds() / 60, 1)
            if self.start_verified else None,
            self.verified_run,
        )
        if self.verified_run:
            self.runs.append(Run(
                self.samples[0].at, self.low_since, self.confirmed_at,
                tuple(item for item in self.samples if item.at < self.low_since),
                self.has_gap, learned_at,
                next((item for item in self.samples if item.at == self.low_since), None),
                tuple(item for item in self.samples if self.low_since <= item.at <= self.confirmed_at),
            ))
        self.samples = []
        self.confirmed_at = self.low_since = None

    def is_stale(self, now):
        return self.last is not None and not (
            0 <= (now - self.last.at).total_seconds() <= self.rules.stale_seconds
        )

    def status(self, now, *, source_error=False):
        from .prediction import estimate as forecast, exclusion, pattern, training_before

        from .spin import SPIN_METHODS, correction, detect
        from .spin_combined import CombinedSpin, combined_base_method

        last = self.last
        if source_error or last is None:
            state = "no_data"
        elif self.is_stale(now):
            state = "stale"
        else:
            state = self.state

        start = self.samples[0].at if self.samples and self.confirmed_at is None else None
        elapsed = max(0, int((now - start).total_seconds())) if start else None
        estimate = reason = baseline = None
        phase = None
        spin_matches = 0
        practical = self.rules.prediction_method in ("spin_practical", "spin_practical_median")
        practical_decision = None
        if not practical and start and state in ("running", "ending", "no_data"):
            phase = detect(self.samples, self.rules).snapshot()
        if state == "stale" or source_error or last is None or last.acquisition_failed:
            reason = "latest_unavailable"
        elif state == "no_data":
            reason = "missing_current"
        elif state in ("running", "ending"):
            if not self.start_verified:
                reason = "unverified_start"
            elif not self.forecast_continuous:
                reason = "missing_current"
            else:
                eligible = [run for run in training_before(self.runs, start)
                            if exclusion(run, self.rules) is None]
                observed = (last.at - start).total_seconds()
                method = self.rules.prediction_method
                baseline = forecast(self.samples, eligible, self.rules, elapsed=elapsed,
                                    has_gap=self.has_gap, method=combined_base_method(method) if practical else "hybrid" if method in SPIN_METHODS else method)
                estimate = baseline
                if practical:
                    machine = CombinedSpin(self.rules, eligible, method)
                    for sample in self.samples:
                        machine.feed((sample.at - start).total_seconds(), sample.amps)
                    estimate, practical_decision = machine.predict(baseline, elapsed)
                    phase = practical_decision.phase if practical_decision.stage != "fallback" else None
                    spin_matches = len(practical_decision.duration_candidates)
                elif method in SPIN_METHODS:
                    estimate, spin_matches = correction(baseline, phase, observed, elapsed,
                                                        eligible, self.rules, method=method)
                if estimate and (estimate.method in SPIN_METHODS or estimate.method in ("spin_practical", "spin_practical_median")):
                    reason = None
                elif estimate and estimate.reason:
                    reason = estimate.reason
                elif observed < 120:
                    reason = "collecting_initial"
                elif not eligible:
                    reason = "no_history"
                elif not any(run.seconds > elapsed for run in eligible):
                    reason = "no_comparable_history"
                elif estimate is None or (estimate.method == "survival_median" and observed >= 300
                                           and self.rules.prediction_method not in ("survival_median", "spin_practical_median")):
                    reason = "missing_current"
        if estimate is not None and not self.verified_run:
            estimate = replace(estimate, confidence="low")
            reason = "short_gap_recovered"
        recent = self.runs[-20:]
        eligible = [run for run in self.runs if exclusion(run, self.rules) is None]
        long_count = sum(pattern(run, self.rules) == "long" for run in eligible)
        stage = phase.name if phase else "normal"
        if state == "finished":
            stage = "finished"
        elif state == "ending" and stage != "stop":
            stage = "checking"
        elif state not in ("running", "ending"):
            stage = state
        spin_applied = bool(estimate and (estimate.method in SPIN_METHODS or estimate.method in ("spin_practical", "spin_practical_median")))
        spin_info = {
            "stage": stage,
            "reason": practical_decision.reason if practical_decision else phase.reason if phase else None,
            "stage_elapsed_seconds": max(0, int(elapsed - phase.anchor))
                                     if phase and stage in ("start", "high", "stop") else None,
            "before_minutes": baseline.minutes if baseline else None,
            "after_minutes": estimate.minutes if estimate else None,
            "similar_phases": spin_matches,
            "confidence": estimate.confidence if spin_applied else "low" if phase else None,
            "has_gap": self.has_gap or bool(phase and phase.gap),
            "applied": spin_applied,
        }
        remaining_seconds = estimate.remaining_seconds if estimate else None
        last_completed = self.last_completion
        # During the resume window, the current finish may not be finalized yet.
        current_finished_at = None
        if state == "finished":
            current_finished_at = self.low_since if self.confirmed_at is not None else (
                last_completed[0] if last_completed else None
            )
        return {
            "state": state,
            "spin": spin_info,
            "current_finished_at": iso(current_finished_at),
            "last_completed_at": iso(last_completed[0]) if last_completed else None,
            "last_completed_duration_minutes": last_completed[1] if last_completed else None,
            "last_completed_verified": last_completed[2] if last_completed else None,
            "remaining_minutes": estimate.minutes if estimate else None,
            "remaining_seconds": remaining_seconds,
            "remaining_range_minutes": [estimate.lower, estimate.upper] if estimate else None,
            "predicted_end_at": iso(now + timedelta(seconds=remaining_seconds if remaining_seconds is not None
                                                     else estimate.minutes * 60)) if estimate else None,
            "prediction_status": ("estimated" if estimate else
                                  "pending" if reason == "collecting_initial" else
                                  "unavailable"),
            "confidence": estimate.confidence if estimate else None,
            "started_at": iso(start),
            "elapsed_minutes": elapsed // 60 if elapsed is not None else None,
            "current_a": last.amps if last and state not in ("stale", "no_data") else None,
            "last_acquired_at": iso(self.last_good.at) if self.last_good else None,
            "learned_runs": len(eligible),
            "total_runs": len(self.runs),
            "excluded_runs": len(self.runs) - len(eligible),
            "exclusion_reasons": {"below_minimum_duration": len(self.runs) - len(eligible)},
            "min_training_seconds": self.rules.min_training_seconds,
            "normal_runs": len(eligible) - long_count,
            "long_runs": long_count,
            "prediction_method": (
                ("duration" if estimate.method == "survival_median" else "waveform") if estimate else None
            ),
            "prediction_variant": estimate.method if estimate else None,
            "prediction_reason": reason,
            "similar_runs": estimate.similar_runs if estimate else 0,
            "estimated_pattern": estimate.pattern if estimate else None,
            "elapsed_seconds": elapsed,
            "history": [{"started_at": iso(run.start), "ended_at": iso(run.end),
                         "duration_minutes": round(run.seconds / 60, 1),
                         "exclusion_reason": exclusion(run, self.rules)}
                        for run in reversed(recent)],
            "current_series": [[iso(item.at), item.amps] for item in self.samples] if start else [],
            "max_gap_seconds": self.rules.max_gap_seconds,
        }


def iso(value):
    return value.astimezone(JST).isoformat(timespec="seconds") if value else None


def csv_samples(stream, device_id):
    reader = csv.DictReader(stream, strict=True)
    fields = reader.fieldnames or []
    if fields:
        fields[0] = fields[0].lstrip("﻿")
    if not {"timestamp_jst", "device_id", "result", "current_a"} <= set(fields):
        raise ValueError("CSVヘッダーを読み取れません")
    while True:
        position = stream.tell()
        try:
            row = next(reader)
        except StopIteration:
            return
        except csv.Error as error:
            if str(error) == "unexpected end of data":
                # Leave the cursor before the writer's unfinished quoted record.
                stream.seek(position)
                return
            raise ValueError("CSV行を読み取れません") from error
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
        yield Sample(at, amps, acquisition_failed=row["result"] != "ok")


class CsvHistory:
    """過去のCSVの解析結果を保持し、最新日の追記分だけを読み込む。"""

    def __init__(self, directory, device_id, rules):
        self.directory = directory
        self.device_id = device_id
        self.rules = rules
        self.prefix = ()
        self.checkpoint = Timeline(rules)
        self.signature = None
        self.timeline = self.checkpoint
        self.offset = 0
        self.anchor = b""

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
        if signature and self.signature and prefix == self.prefix:
            latest, former = signature[-1], self.signature[-1]
            if latest[:2] == former[:2] and latest[2] > former[2]:
                appended = self._latest(latest, self.offset, self.anchor)
                if appended is not None:
                    samples, self.offset, self.anchor = appended
                    for sample in samples:
                        self.timeline.feed(sample)
                    self.signature = signature
                    return self.timeline
        if prefix[:len(self.prefix)] == self.prefix:
            checkpoint = self.checkpoint.fork()
            pending = prefix[len(self.prefix):]
        else:
            checkpoint = Timeline(self.rules)
            pending = prefix
        self._apply(checkpoint, pending)
        timeline = checkpoint.fork()
        offset, anchor = 0, b""
        if signature:
            samples, offset, anchor = self._latest(signature[-1])
            for sample in samples:
                timeline.feed(sample)
        self.offset, self.anchor = offset, anchor
        self.prefix, self.checkpoint = prefix, checkpoint
        self.signature, self.timeline = signature, timeline
        return timeline

    def _latest(self, file, offset=0, anchor=b""):
        path, _, size, _ = file
        with path.open("rb") as stream:
            if offset:
                stream.seek(offset - len(anchor))
                if stream.read(len(anchor)) != anchor:
                    return None
                stream.seek(0)
                header = stream.readline()
            else:
                header = b""
            stream.seek(offset)
            data = stream.read(size - offset)
            last_line = data.rfind(b"\n") + 1
            if not last_line:
                return [], offset, anchor
            complete = data[:last_line]
            decoded = (header + complete).decode("utf-8")
            records = StringIO(decoded, newline="")
            samples = list(csv_samples(records, self.device_id))
            if records.tell() < len(decoded):
                consumed = len(decoded[:records.tell()].encode("utf-8")) - len(header)
                complete = complete[:consumed]
            return samples, offset + len(complete), (anchor + complete)[-256:]

    def _apply(self, timeline, files):
        for file in files:
            samples, _, _ = self._latest(file)
            for sample in samples:
                timeline.feed(sample)


@dataclass(frozen=True)
class Estimate:
    minutes: int
    lower: int
    upper: int
    confidence: str
    method: str = "legacy"
    similar_runs: int = 0
    pattern: Optional[str] = None
    reason: Optional[str] = None
    remaining_seconds: Optional[int] = None

    @property
    def exact_minutes(self):
        return self.remaining_seconds / 60 if self.remaining_seconds is not None else self.minutes


def profile(samples, rules):
    """序盤からの推移と直近5分を同じ経過時点で比較する。"""
    valid = [sample for sample in samples if sample.amps is not None]
    if len(valid) < 3:
        return None
    currents = [sample.amps for sample in valid]
    scale = rules.start_a
    good_seconds = high_seconds = 0
    has_gap = len(valid) != len(samples)
    for left, right in zip(samples, samples[1:]):
        seconds = (right.at - left.at).total_seconds()
        if left.amps is None or right.amps is None or seconds > rules.max_gap_seconds:
            has_gap = True
            continue
        good_seconds += seconds
        if left.amps >= scale:
            high_seconds += seconds
    recent = [sample.amps for sample in valid
              if (valid[-1].at - sample.at).total_seconds() <= 300]
    stride = max(1, len(currents) // 3)
    sections = (currents[:stride], currents[stride:2 * stride], currents[2 * stride:])
    return (
        fmean(currents) / scale,
        (max(currents) - min(currents)) / scale,
        high_seconds / max(good_seconds, 1),
        fmean(recent) / scale,
        *(fmean(section) / scale for section in sections),
    ), has_gap


def predict(samples, runs, rules, *, elapsed=None):
    if len(samples) < 3 or samples[-1].amps is None:
        return None
    observed = (samples[-1].at - samples[0].at).total_seconds()
    elapsed = max(observed, elapsed) if elapsed is not None else observed
    if observed < 120:
        return None
    current_profile = profile(samples, rules)
    if current_profile is None:
        return None
    current, current_has_gap = current_profile
    candidates = []
    for run in runs:
        if run.seconds <= elapsed:
            continue
        prefix = tuple(item for item in run.samples
                       if (item.at - run.start).total_seconds() <= observed)
        previous_profile = profile(prefix, rules)
        if previous_profile is None:
            continue
        previous, _ = previous_profile
        distance = fmean(abs(a - b) for a, b in zip(current, previous))
        candidates.append((distance, (run.seconds - elapsed) / 60, run.has_gap))
    if not candidates:
        return None

    closest = sorted(candidates)[:5]
    weights = [(0.5 if has_gap else 1) / (0.15 + distance)
               for distance, _, has_gap in closest]
    point = sum(weight * item[1] for weight, item in zip(weights, closest)) / sum(weights)
    remaining = [item[1] for item in closest]
    confidence = "low"
    margin = max(10, math.ceil(point * 0.4))
    if (not current_has_gap and not any(item[2] for item in closest)
            and len(closest) >= 3 and observed >= 300
            and median(item[0] for item in closest) <= 0.5):
        confidence = "medium"
        margin = max(5, math.ceil(point * 0.2))
        if len(closest) == 5 and max(remaining) - min(remaining) <= 8 and closest[-1][0] <= 0.25:
            confidence = "high"
            margin = 3
    return Estimate(max(1, round(point)), max(1, math.floor(min(remaining) - margin)),
                    math.ceil(max(remaining) + margin), confidence, similar_runs=len(closest))
