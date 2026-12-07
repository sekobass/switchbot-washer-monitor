"""観測済み電流だけから終了前工程を推定する。"""

import math
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from statistics import median
from typing import Optional

from .model import Estimate, iso

SPIN_A = 0.9
STOP_A = 0.18
MIN_HIGH_SECONDS = 120
MIN_RUN_SECONDS = 900
STOP_SECONDS = 40
TAIL_WINDOW_SECONDS = 240
SPIN_METHODS = ("spin_adjusted", "spin_90s")


@dataclass(frozen=True)
class Phase:
    name: str = "normal"
    at: float = 0
    anchor: float = 0
    episode: Optional[float] = None
    reason: str = "waiting_for_transition"
    gap: bool = False
    mean: float = 0
    middle: float = 0
    variance: float = 0
    peak: float = 0
    rise: float = 0
    prior_low: float = 0
    high: float = 0
    transitions: int = 0


class SpinDetector:
    """開始から順に一度ずつ処理する。終了確定は既存のTimelineが管理する。"""

    def __init__(self, rules):
        self.rules = rules
        self.phase = Phase()
        self.previous = None
        self.cadences = deque(maxlen=2)
        self.band = None
        self.band_since = 0
        self.window = deque()
        self.events = []

    def change(self, name, at, anchor, reason, *, episode=None):
        self.phase = Phase(name, at, anchor, episode, reason, self.phase.gap)
        self.events.append(self.phase)

    def feed(self, at, amps):
        previous = self.previous
        if previous and at <= previous[0]:
            return
        self.previous = at, amps
        span = at - previous[0] if previous else 0
        missing = amps is None or (previous and (
            previous[1] is None or span > self.rules.max_gap_seconds
            or (len(self.cadences) == 2 and max(self.cadences) <= 30 and 35 < span < 55)
        ))
        if missing:
            self.phase = Phase(self.phase.name, gap=True, episode=self.phase.episode)
            self.change("normal", at, at, "gap")
            self.band = None
            self.window.clear()
            self.cadences.clear()
        elif previous:
            self.cadences.append(span)
            self.window.append((previous[0], at, previous[1]))
        while self.window and self.window[0][1] <= at - 180:
            self.window.popleft()
        if amps is None:
            return

        band = "high" if amps >= SPIN_A else "low" if amps <= STOP_A else "middle"
        last_band, last_since = self.band, self.band_since
        if band != last_band:
            self.band, self.band_since = band, at
        held = at - self.band_since
        name = self.phase.name
        if name == "normal":
            prior_low = at - last_since
            rise = (amps - previous[1]) / span if previous and not missing else 0
            if (at >= MIN_RUN_SECONDS and band == "high" and last_band in ("low", "middle")
                    and previous[1] <= 0.65 and prior_low >= 40
                    and amps - previous[1] >= 0.35 and (rise >= 0.006 or amps >= 1.8)):
                self.change("start", at, at, "rise_after_low", episode=at)
                self.peak, self.rise, self.prior_low = amps, rise, prior_low
                self.transitions = 1
        elif name == "start":
            self.peak = max(self.peak, amps)
            if band != "high":
                self.change("normal", at, at, "high_not_sustained", episode=self.phase.episode)
            elif held >= MIN_HIGH_SECONDS:
                mean, middle, variance = self.statistics(at)
                if mean >= SPIN_A and middle >= SPIN_A and (variance <= 0.18 or self.peak >= 1.8):
                    self.change("high", at, self.band_since, "sustained_high", episode=self.phase.episode)
                elif held >= 240:
                    self.change("normal", at, at, "unstable_high", episode=self.phase.episode)
        elif name == "high" and band != "high" and held >= STOP_SECONDS:
            if band == "low":
                self.change("stop", at, self.band_since, "sustained_drop", episode=self.phase.episode)
            elif held >= MIN_HIGH_SECONDS:
                self.change("normal", at, at, "middle_load_returned", episode=self.phase.episode)
        elif name == "stop":
            if band == "high" and held >= 60:
                self.transitions += 1
                self.change("high", at, self.band_since, "spin_resumed", episode=self.phase.episode)
            elif (band == "middle" and held >= 60) or at - self.phase.anchor > TAIL_WINDOW_SECONDS:
                self.change("normal", at, at, "tail_did_not_finish", episode=self.phase.episode)

    def statistics(self, at):
        spans = [(value, end - max(start, at - 180))
                 for start, end, value in self.window if value >= SPIN_A]
        seconds = sum(span for _, span in spans)
        if not seconds:
            return 0, 0, 0
        mean = sum(value * span for value, span in spans) / seconds
        variance = sum(span * (value - mean) ** 2 for value, span in spans) / seconds
        cumulative = 0
        for middle, span in sorted(spans):
            cumulative += span
            if cumulative >= seconds / 2:
                return mean, middle, variance

    def snapshot(self):
        phase = self.phase
        if phase.episode is None or phase.name == "normal":
            return phase
        at = self.previous[0]
        mean, middle, variance = self.statistics(at)
        high = at - self.band_since if self.band == "high" else 0
        return Phase(phase.name, phase.at, phase.anchor, phase.episode, phase.reason, phase.gap,
                     mean, middle, variance, self.peak, self.rise, self.prior_low, high, self.transitions)


def detect(samples, rules):
    detector = SpinDetector(rules)
    for sample in samples:
        detector.feed((sample.at - samples[0].at).total_seconds(), sample.amps)
    return detector


def reference_phase(run, rules):
    """終了近傍の最後の高負荷から求める事後評価用の代理ラベル。"""
    samples = run.samples + ((run.end_sample,) if run.end_sample else ())
    block = None
    marks = None
    previous = None
    for sample in samples:
        at = (sample.at - run.start).total_seconds()
        continuous = previous is not None and 0 < at - previous <= rules.max_gap_seconds
        previous = at
        if not continuous or sample.amps is None:
            block = None
        if sample.amps is None:
            continue
        if sample.amps >= SPIN_A:
            if block is None:
                block = at
        else:
            if (block is not None and at - block >= MIN_HIGH_SECONDS and sample.amps <= STOP_A
                    and 0 <= run.seconds - at <= TAIL_WINDOW_SECONDS):
                marks = block, at
            block = None
    return marks


@lru_cache(maxsize=128)
def learned_phase(run, rules):
    marks = reference_phase(run, rules)
    if run.has_gap or marks is None:
        return ()
    start, stop = marks
    detector = SpinDetector(rules)
    snapshots = []
    for sample in run.samples:
        at = (sample.at - run.start).total_seconds()
        detector.feed(at, sample.amps)
        phase = detector.snapshot()
        if (phase.name in ("start", "high", "stop") and not phase.gap
                and abs(phase.episode - start) <= 120
                and (phase.name != "stop" or abs(phase.anchor - stop) <= 90)):
            snapshots.append((at, phase))
    return tuple(snapshots)


def correction(base, phase, observed, elapsed, runs, rules, *, method):
    """同じ工程年齢の過去スナップショットから終了までの時間を比較する。"""
    if (phase.name not in ("start", "high", "stop") or phase.gap
            or elapsed - observed > rules.max_gap_seconds):
        return base, 0
    matches = []
    age = observed - phase.anchor
    for run in runs:
        if run.seconds < rules.min_training_seconds:
            continue
        long_observed = elapsed >= rules.long_run_seconds
        if long_observed and run.seconds < rules.long_run_seconds:
            continue
        trace = learned_phase(run, rules)
        earlier = [(at, past) for at, past in trace if past.name == phase.name
                   and 0 <= age - (at - past.anchor) <= 60]
        if not earlier:
            continue
        at, past = min(earlier, key=lambda pair: age - (pair[0] - pair[1].anchor))
        duration_distance = abs(phase.episode - past.episode) / 1200
        shape_distance = (abs(phase.mean - past.mean) + abs(phase.middle - past.middle)
                          + abs(phase.variance - past.variance) + abs(phase.peak - past.peak) / 4
                          + abs(phase.prior_low - past.prior_low) / 300
                          + abs(phase.rise - past.rise) * 5
                          + abs(phase.high - past.high) / 180
                          + abs(phase.transitions - past.transitions) / 4)
        distance = duration_distance + shape_distance
        remaining = run.seconds - at - (age - (at - past.anchor)) - (elapsed - observed)
        if distance <= 1.5 and remaining >= -60:
            matches.append((distance, max(0, remaining)))
    matches.sort()
    close = [remaining for distance, remaining in matches[:5]
             if distance <= matches[0][0] + 0.55]
    needed = 1 if phase.name == "stop" else 2
    if len(close) < needed:
        if method == "spin_90s" and phase.name == "stop":
            close = [max(0, 90 - (elapsed - phase.anchor))]
            fallback = True
        else:
            return base, len(close)
    else:
        fallback = False
    middle = median(close)
    spread = max(close) - min(close)
    confidence = "medium" if not fallback and len(close) >= 3 and spread <= 120 else "low"
    margin = 45 if confidence == "medium" else 120
    result = Estimate(
        max(0, round(middle / 60)), max(0, math.floor((min(close) - margin) / 60)),
        math.ceil((max(close) + margin) / 60), confidence,
        "spin_90s" if fallback else "spin_adjusted", 0 if fallback else len(close),
    )
    return result, result.similar_runs


def detection_report(detector, run, rules):
    """事後ラベルに対する検出・復帰を、ライブ検出の履歴から集計する。"""
    marks = reference_phase(run, rules)
    events = detector.events
    starts = [event for event in events if event.name == "start"]
    stops = [event for event in events if event.name == "stop"]

    def result(candidates, reference, tolerance):
        matches = [event for event in candidates if abs(event.anchor - reference) <= tolerance]
        match = min(matches, key=lambda event: (abs(event.anchor - reference), event.at), default=None)
        false = [event for event in candidates if abs(event.anchor - reference) > tolerance]
        return {
            "reference_elapsed_seconds": reference,
            "detected_elapsed_seconds": match.at if match else None,
            "detected_at": iso(run.start + timedelta(seconds=match.at)) if match else None,
            "anchor_elapsed_seconds": match.anchor if match else None,
            "delay_seconds": match.at - reference if match else None,
            "confirmation_lag_seconds": match.at - match.anchor if match else None,
            "missed": match is None,
            "off_reference": len(false),
            "recovered": sum(any(
                later.at > event.at and later.episode == event.episode and later.name in (
                    ("normal", "high") if event.name == "stop" else ("normal",)
                ) for later in events
            ) for event in false),
        }

    return {
        "reference_available": marks is not None,
        "start": result(starts, marks[0], 120) if marks else None,
        "stop": result(stops, marks[1], 90) if marks else None,
        "events": [{"stage": event.name, "elapsed_seconds": event.at,
                    "anchor_seconds": event.anchor, "reason": event.reason} for event in events],
    }
