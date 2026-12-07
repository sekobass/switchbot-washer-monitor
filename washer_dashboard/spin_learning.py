"""完了履歴から最終高負荷工程を抽出し、同じ工程年齢で照合する。"""

import math
from dataclasses import dataclass
from functools import lru_cache
from statistics import median

from .model import Estimate, iso
from .spin import SimpleRules, missing_interval, reference_phase, simple_correction


@dataclass(frozen=True)
class SpinProfile:
    start: float
    stop: float
    tail: float
    segments: tuple

    @property
    def duration(self):
        return self.stop - self.start

    def features_at(self, age):
        seconds = total = squares = peak = 0.0
        for offset, span, amps in self.segments:
            if offset >= age:
                break
            weight = min(span, age - offset)
            seconds += weight
            total += weight * amps
            squares += weight * amps ** 2
            if offset <= 120:
                peak = max(peak, amps)
        mean = total / seconds
        return mean, max(0, squares / seconds - mean ** 2), peak


@lru_cache(maxsize=128)
def profile(run, rules):
    cfg = SimpleRules()
    marks = reference_phase(run, rules, high_a=cfg.high_a, low_a=cfg.low_a)
    if marks is None:
        return None
    return build_profile(run, rules, *marks)


def build_profile(run, rules, start, stop):
    samples = run.samples + ((run.end_sample,) if run.end_sample else ())
    samples = [(sample.at - run.start, sample.amps) for sample in samples]
    segments = []
    cadences = []
    previous = None
    for delta, amps in samples:
        at = delta.total_seconds()
        if at < start:
            continue
        if at > stop:
            break
        if previous is not None:
            span = at - previous[0]
            if span <= 0 or missing_interval(amps, previous, span, cadences[-2:], rules):
                return None
            cadences.append(span)
            segments.append((previous[0] - start, span, previous[1]))
        previous = at, amps
    return SpinProfile(start, stop, run.seconds - stop, tuple(segments)) if segments else None


def learned_correction(base, phase, observed, elapsed, runs, rules):
    if phase.name not in ("high", "stop") or elapsed - observed > rules.max_gap_seconds:
        return base
    age = (phase.anchor if phase.name == "stop" else observed) - phase.episode
    if age < SimpleRules().high_seconds:
        return base
    matches = []
    for run in runs:
        if run.seconds < rules.min_training_seconds or (
            elapsed >= rules.long_run_seconds and run.seconds < rules.long_run_seconds
        ):
            continue
        example = profile(run, rules)
        if example is None or abs(example.start - phase.episode) > 360:
            continue
        if phase.name == "high" and example.duration <= age + elapsed - observed:
            continue
        if phase.name == "stop" and abs(example.duration - age) > 120:
            continue
        average, variance, peak = example.features_at(min(age, example.duration))
        if abs(phase.mean - average) > 0.35 or abs(phase.variance - variance) > 0.4:
            continue
        score = (abs(example.start - phase.episode) / 180 + abs(phase.mean - average) * 2
                 + abs(phase.variance - variance) + abs(phase.peak - peak) / 4)
        remaining = example.duration - age + example.tail - (elapsed - observed)
        matches.append((score, remaining))
    matches.sort()
    close = [remaining for score, remaining in matches[:5] if score <= matches[0][0] + 1]
    if len(close) < 2 or max(close) - min(close) > 300:
        return base
    if phase.name == "stop":
        return simple_correction(base, phase, observed, elapsed, rules, method="spin_learned")
    return estimate_from_matches(close, "spin_learned")


def estimate_from_matches(remaining, method, *, minimum_minutes=0):
    lower = max(0, math.floor((min(remaining) - 60) / 60))
    point = max(minimum_minutes, round(median(remaining) / 60))
    upper = max(point, math.ceil((max(remaining) + 60) / 60))
    confidence = "medium" if len(remaining) >= 3 and max(remaining) - min(remaining) <= 120 else "low"
    return Estimate(point, min(point, lower), upper, confidence, method, len(remaining))



def duration_review(example):
    # 隣接する120秒窓で持続的な電流水準の差を探す。
    # 高負荷のまま移行する工程を切り分ける根拠としては使わない。
    window_seconds = 120
    sums = [0.0] * int(example.duration // window_seconds)
    weights = [0.0] * len(sums)
    for offset, span, amps in example.segments:
        end = offset + span
        while offset < end:
            index = int(offset // window_seconds)
            if index >= len(sums):
                break
            boundary = min(end, (index + 1) * window_seconds)
            sums[index] += amps * (boundary - offset)
            weights[index] += boundary - offset
            offset = boundary
    means = [total / weight if weight else None for total, weight in zip(sums, weights)]
    return [index * window_seconds for index, (left, right) in enumerate(zip(means, means[1:]), 1)
            if left is not None and right is not None and abs(left - right) >= 0.30]

def duration_report(runs, rules):
    from datetime import timedelta

    cohorts = {"normal": [], "long": []}
    for run in runs:
        if run.seconds < rules.min_training_seconds:
            continue
        example = profile(run, rules)
        if example is None:
            continue
        average, variance, peak = example.features_at(example.duration)
        group = "long" if run.seconds >= rules.long_run_seconds else "normal"
        cohorts[group].append({
            "run_start": iso(run.start), "spin_start": iso(run.start + timedelta(seconds=example.start)),
            "spin_stop": iso(run.start + timedelta(seconds=example.stop)),
            "spin_seconds": example.duration, "spin_start_elapsed_seconds": example.start,
            "stop_to_end_seconds": example.tail, "mean_a": round(average, 3),
            "variance_a2": round(variance, 4), "acceleration_peak_a": peak,
            "extended_plateau_review": example.duration > 600,
            "internal_level_shift_seconds": duration_review(example) if example.duration > 600 else [],
            "combined_normal_eligible": group == "normal" and example.duration <= 600,
        })
    return {group: {"profile_count": len(rows), "profiles": rows,
                    "median_spin_seconds": median(row["spin_seconds"] for row in rows) if rows else None,
                    "min_spin_seconds": min((row["spin_seconds"] for row in rows), default=None),
                    "max_spin_seconds": max((row["spin_seconds"] for row in rows), default=None)}
            for group, rows in cohorts.items()}
