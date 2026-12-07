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
SIMPLE_METHODS = ("spin_simple_legacy", "spin_simple", "spin_learned")
SPIN_METHODS = ("spin_adjusted", "spin_90s", *SIMPLE_METHODS)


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

    def __init__(self, rules, *, diagnostics=False):
        self.rules = rules
        self.phase = Phase()
        self.previous = None
        self.cadences = deque(maxlen=2)
        self.band = None
        self.band_since = 0
        self.window = deque()
        self.events = []
        self.checks = [] if diagnostics else None

    def change(self, name, at, anchor, reason, *, episode=None):
        self.phase = Phase(name, at, anchor, episode, reason, self.phase.gap)
        self.events.append(self.phase)

    def feed(self, at, amps):
        previous = self.previous
        if previous and at <= previous[0]:
            return
        self.previous = at, amps
        span = at - previous[0] if previous else 0
        missing = missing_interval(amps, previous, span, self.cadences, self.rules)
        if missing:
            self.check(at, "missing_sample_or_interval")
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
            if band != "high":
                self.check(at, "stop_requires_high_phase")
                return
            before = previous[1] if previous and not missing else None
            checks = {
                "start_too_early": at >= MIN_RUN_SECONDS,
                "start_missing_low_precursor": (last_band in ("low", "middle")
                                                and before is not None and before <= 0.65),
                "start_precursor_under_40s": prior_low >= 40,
                "start_rise_under_035a": before is not None and amps - before >= 0.35,
                "start_no_slope_or_peak": rise >= 0.006 or amps >= 1.8,
            }
            for key, passed in checks.items():
                if not passed:
                    self.check(at, key)
            if all(checks.values()):
                self.change("start", at, at, "rise_after_low", episode=at)
                self.peak, self.rise, self.prior_low = amps, rise, prior_low
                self.transitions = 1
        elif name == "start":
            self.peak = max(self.peak, amps)
            if band != "high":
                self.check(at, "high_under_120s_or_interrupted")
                self.change("normal", at, at, "high_not_sustained", episode=self.phase.episode)
            elif held >= MIN_HIGH_SECONDS:
                mean, middle, variance = self.statistics(at)
                if mean >= SPIN_A and middle >= SPIN_A and (variance <= 0.18 or self.peak >= 1.8):
                    self.change("high", at, self.band_since, "sustained_high", episode=self.phase.episode)
                else:
                    self.check(at, "high_statistics_or_peak_failed")
                if self.phase.name == "start" and held >= 240:
                    self.change("normal", at, at, "unstable_high", episode=self.phase.episode)
        elif name == "high" and band != "high":
            if band != "low":
                self.check(at, "stop_above_018a")
            elif held < STOP_SECONDS:
                self.check(at, "stop_low_under_40s")
            if held < STOP_SECONDS:
                return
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

    def check(self, at, reason):
        if self.checks is not None:
            self.checks.append((at, reason))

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


def missing_interval(amps, previous, span, cadences, rules):
    return amps is None or (previous is not None and (
        previous[1] is None or span > rules.max_gap_seconds
        or (len(cadences) == 2 and max(cadences) <= 30 and 35 < span < 55)
    ))


def detect(samples, rules, *, simple=False):
    detector = SimpleSpinDetector(rules) if simple else SpinDetector(rules)
    for sample in samples:
        detector.feed((sample.at - samples[0].at).total_seconds(), sample.amps)
    return detector


def reference_phase(run, rules, *, high_a=SPIN_A, low_a=STOP_A):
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
        if sample.amps >= high_a:
            if block is None:
                block = at
        else:
            if (block is not None and at - block >= MIN_HIGH_SECONDS and sample.amps <= low_a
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
        details = []
        for event in false:
            restoration = next((later for later in events
                                if later.at > event.at and later.episode == event.episode
                                and later.name in (("normal", "high") if event.name == "stop"
                                                   else ("normal",))), None)
            details.append({
                "detected_elapsed_seconds": event.at, "anchor_elapsed_seconds": event.anchor,
                "recovered_after_seconds": restoration.at - event.at if restoration else None,
                "recovery_reason": restoration.reason if restoration else None,
            })
        delays = [item["recovered_after_seconds"] for item in details
                  if item["recovered_after_seconds"] is not None]
        return {
            "reference_elapsed_seconds": reference,
            "detected_elapsed_seconds": match.at if match else None,
            "detected_at": iso(run.start + timedelta(seconds=match.at)) if match else None,
            "anchor_elapsed_seconds": match.anchor if match else None,
            "delay_seconds": match.at - reference if match else None,
            "confirmation_lag_seconds": match.at - match.anchor if match else None,
            "missed": match is None,
            "off_reference": len(false),
            "recovered": len(delays),
            "recovery_median_seconds": median(delays) if delays else None,
            "off_reference_events": details,
        }


    stop = result(stops, marks[1], 90) if marks else None
    checks = {}
    if detector.checks is not None:
        first = marks[0] - 60 if marks else max(0, run.seconds - 900)
        last = marks[1] + 90 if marks else run.seconds
        for at, reason in detector.checks:
            if first <= at <= last:
                checks[reason] = checks.get(reason, 0) + 1
    if stop and stop["missed"]:
        stop["miss_reasons"] = list(checks)
        if not checks:
            stop["miss_reasons"].append("no_matching_stop_in_reference_window")
        if marks[1] >= run.seconds:
            stop["miss_reasons"].append("first_reference_low_at_recorded_end")
    return {
        "reference_available": marks is not None,
        "reference_reason": None if marks else "no_qualified_reference_high_to_low_near_end",
        "start": result(starts, marks[0], 120) if marks and not isinstance(detector, SimpleSpinDetector) else None,
        "stop": stop,
        "failed_checks": checks,
        "events": [{"stage": event.name, "elapsed_seconds": event.at,
                    "anchor_seconds": event.anchor, "reason": event.reason} for event in events],
    }


@dataclass(frozen=True)
class SimpleRules:
    high_a: float = 0.9
    high_seconds: int = 120
    low_a: float = 0.2
    confirm_seconds: int = 0
    finish_seconds: int = 120


SIMPLE_LEGACY = SimpleRules(confirm_seconds=20, finish_seconds=90)


class SimpleSpinDetector(SpinDetector):
    """開始候補を条件とせず、高負荷から低負荷への移行だけで停止を捉える。"""

    def __init__(self, rules, settings=SimpleRules(), *, diagnostics=False):
        super().__init__(rules, diagnostics=diagnostics)
        self.settings = settings
        self.high_since = None
        self.low_since = None
        self.armed_episode = None
        self.high_sum = self.high_squared = self.high_span = self.acceleration_peak = 0.0

    def reset(self, at, reason):
        episode = self.phase.episode
        if self.phase.name in ("high", "stop") or reason == "gap":
            self.change("normal", at, at, reason, episode=episode)
        self.high_since = self.low_since = self.armed_episode = None
        self.high_sum = self.high_squared = self.high_span = self.acceleration_peak = 0.0

    def feed(self, at, amps):
        previous = self.previous
        if previous and at <= previous[0]:
            return
        self.previous = at, amps
        span = at - previous[0] if previous else 0
        cfg = self.settings
        missing = missing_interval(amps, previous, span, self.cadences, self.rules)
        if missing:
            self.check(at, "missing_sample_or_interval")
            self.reset(at, "gap")
            self.cadences.clear()
        elif previous:
            self.cadences.append(span)
        if amps is None:
            return

        high = amps >= cfg.high_a
        if self.phase.name == "stop":
            if high:
                if self.high_since is None:
                    self.high_since = at
                if at - self.high_since >= 60:
                    resumed = self.high_since
                    self.reset(at, "sustained_high_resumed")
                    self.high_since = resumed
            else:
                self.high_since = None
            if self.phase.name == "stop":
                if at - self.phase.anchor <= TAIL_WINDOW_SECONDS:
                    return
                self.reset(at, "stop_window_expired")

        if high:
            if self.low_since is not None:
                self.check(at, "low_confirmation_interrupted")
            self.low_since = self.armed_episode = None
            if self.high_since is None:
                self.high_since = at
                self.high_sum = self.high_squared = self.high_span = 0.0
                self.acceleration_peak = amps
            age = at - self.high_since
            if age <= 120:
                self.acceleration_peak = max(amps, self.acceleration_peak)
            if previous and not missing and previous[1] >= cfg.high_a:
                weight = min(span, age)
                self.high_span += weight
                self.high_sum += previous[1] * weight
                self.high_squared += previous[1] ** 2 * weight
            if age >= cfg.high_seconds and self.phase.name != "high":
                self.change("high", at, self.high_since, "simple_sustained_high", episode=self.high_since)
            return

        if self.high_since is not None:
            if at - self.high_since >= cfg.high_seconds and amps <= cfg.low_a:
                self.armed_episode = self.high_since
            else:
                self.check(at, "low_threshold_not_met" if amps > cfg.low_a else "high_duration_too_short")
        if self.phase.name == "high":
            # 高負荷の最後の観測から現在の低下までは、直前値の保持区間。
            if previous and not missing and previous[1] >= cfg.high_a:
                self.high_span += span
                self.high_sum += previous[1] * span
                self.high_squared += previous[1] ** 2 * span
            self.change("normal", at, at, "simple_high_ended", episode=self.phase.episode)
        self.high_since = None

        if amps > cfg.low_a or self.armed_episode is None:
            if amps <= cfg.low_a:
                self.check(at, "no_qualified_high_before_low")
            if self.low_since is not None:
                self.check(at, "low_confirmation_interrupted")
            self.low_since = self.armed_episode = None
            return

        if self.low_since is None:
            self.low_since = at
            if not cfg.confirm_seconds:
                self.change("stop", at, at, "simple_confirmed_drop", episode=self.armed_episode)
            else:
                self.check(at, "low_confirmation_pending")
        elif at - self.low_since >= cfg.confirm_seconds:
            self.change("stop", at, self.low_since, "simple_confirmed_drop", episode=self.armed_episode)
        else:
            self.check(at, "low_confirmation_pending")

    def snapshot(self):
        if self.phase.name not in ("high", "stop") or not self.high_span:
            return self.phase
        current_mean = self.high_sum / self.high_span
        variance = max(0, self.high_squared / self.high_span - current_mean ** 2)
        return Phase(self.phase.name, self.phase.at, self.phase.anchor, self.phase.episode,
                     self.phase.reason, self.phase.gap, mean=current_mean, variance=variance,
                     peak=self.acceleration_peak, high=self.high_span)


def simple_correction(base, phase, observed, elapsed, rules, settings=SimpleRules(), *, method=None):
    if (phase.name != "stop" or elapsed - observed > rules.max_gap_seconds
            or elapsed - phase.anchor > TAIL_WINDOW_SECONDS):
        return base
    remaining = max(0, settings.finish_seconds - (elapsed - phase.anchor))
    return Estimate(round(remaining / 60), max(0, math.floor((remaining - 60) / 60)),
                    math.ceil((remaining + 60) / 60), "low", method or ("spin_simple_legacy" if settings == SIMPLE_LEGACY else "spin_simple"))
