"""Pi版 d2cce2a の予測式。共通の時系列評価で比較するために保持する。"""

import math
from dataclasses import replace
from functools import lru_cache
from statistics import fmean, median

from .model import COMPARISON_SECONDS, Estimate

MIN_OBSERVED_SECONDS = 120


def interval_missing(left, right, short_cadence, rules):
    seconds = (right.at - left.at).total_seconds()
    return (left.amps is None or right.amps is None or seconds > rules.max_gap_seconds
            or short_cadence and seconds > 35)


def profile(samples, rules, seconds):
    """開始から同じ秒数を切り出し、観測で挟まれた区間だけを積算する。"""
    if not samples or seconds <= 0:
        return None
    start = samples[0].at
    # 全体、直近5分、経過時間で等分した3区間。
    windows = [(0, seconds), (max(0, seconds - 300), seconds)]
    windows.extend((seconds * i / 3, seconds * (i + 1) / 3) for i in range(3))
    covered = [0.0] * len(windows)
    totals = [0.0] * len(windows)
    high = 0.0
    low_a, high_a = math.inf, -math.inf
    offsets = [(sample.at - start).total_seconds() for sample in samples]
    for i, (left, right) in enumerate(zip(samples, samples[1:])):
        offset = offsets[i]
        if offset >= seconds:
            break
        end = offsets[i + 1]
        # A missing row has no explicit marker. Recognize a skip between
        # neighboring 20-second intervals without rejecting legacy 60-second data.
        short_cadence = (0 < i < len(samples) - 2
                         and 10 <= offset - offsets[i - 1] <= 30
                         and 10 <= offsets[i + 2] - end <= 30)
        if interval_missing(left, right, short_cadence, rules):
            continue
        for i, (lower, upper) in enumerate(windows):
            span = max(0, min(end, upper) - max(offset, lower))
            covered[i] += span
            totals[i] += span * left.amps
        if end > offset:
            high += (min(end, seconds) - offset) if left.amps >= rules.start_a else 0
            low_a = min(low_a, left.amps)
            high_a = max(high_a, left.amps)
    coverage = min(span / (upper - lower) for span, (lower, upper) in zip(covered, windows))
    if coverage < 0.75:
        return None
    means = [total / span / rules.start_a for total, span in zip(totals, covered)]
    return (means[0], (high_a - low_a) / rules.start_a, high / covered[0], *means[1:]), coverage


@lru_cache(maxsize=2048)
def historical_profile(run, rules, seconds):
    return profile(run.samples, rules, seconds)


def predict(samples, runs, rules, *, elapsed=None):
    if not samples or samples[-1].amps is None:
        return None
    observed = (samples[-1].at - samples[0].at).total_seconds()
    shared = int(observed // COMPARISON_SECONDS) * COMPARISON_SECONDS
    elapsed = max(observed, elapsed) if elapsed is not None else observed
    if shared < MIN_OBSERVED_SECONDS:
        return None
    current = profile(samples, rules, shared)
    if current is None:
        return None
    features, coverage = current
    candidates = []
    for run in runs:
        if run.seconds <= elapsed:
            continue
        previous = historical_profile(run, rules, shared)
        if previous is None:
            continue
        prior_features, prior_coverage = previous
        distance = fmean(abs(a - b) for a, b in zip(features, prior_features))
        candidates.append((distance, (run.seconds - elapsed) / 60,
                           run.has_gap or prior_coverage < 0.99))
    if not candidates:
        return None

    closest = sorted(candidates)[:5]
    weights = [(0.5 if has_gap else 1) / (0.15 + distance)
               for distance, _, has_gap in closest]
    point = sum(weight * item[1] for weight, item in zip(weights, closest)) / sum(weights)
    remaining = [item[1] for item in closest]
    confidence = "low"
    margin = max(10, math.ceil(point * 0.4))
    gapped = coverage < 0.99 or any(
        left.amps is None or right.amps is None
        or (right.at - left.at).total_seconds() > rules.max_gap_seconds
        for left, right in zip(samples, samples[1:])
    )
    if (not gapped and not any(item[2] for item in closest)
            and len(closest) >= 3 and shared >= 300
            and median(item[0] for item in closest) <= 0.35):
        confidence = "medium"
        margin = max(5, math.ceil(point * 0.25))
        if len(closest) == 5 and max(remaining) - min(remaining) <= 8 and closest[-1][0] <= 0.20:
            confidence = "high"
            margin = max(3, math.ceil(point * 0.15))
    return replace(make_estimate(point, remaining, margin, confidence), similar_runs=len(closest))


def make_estimate(point, remaining, margin, confidence):
    return Estimate(max(1, round(point)), max(1, math.floor(min(remaining) - margin)),
                    math.ceil(max(remaining) + margin), confidence)


def forecast(samples, runs, rules, elapsed):
    observed = (samples[-1].at - samples[0].at).total_seconds()
    elapsed = max(elapsed, observed)
    if observed < MIN_OBSERVED_SECONDS:
        reason = "collecting_initial"
    elif not runs:
        reason = "no_history"
    else:
        estimate = predict(samples, runs, rules, elapsed=elapsed)
        if estimate is not None:
            return estimate, "waveform", None
        shared = int(observed // COMPARISON_SECONDS) * COMPARISON_SECONDS
        reason = "missing_current" if profile(samples, rules, shared) is None else "no_comparable_history"

    remaining = [(run.seconds - elapsed) / 60 for run in runs if run.seconds > elapsed]
    if remaining:
        point = median(remaining)
        return make_estimate(point, remaining, max(12, math.ceil(point * 0.5)), "low"), "duration", reason
    return None, None, reason
