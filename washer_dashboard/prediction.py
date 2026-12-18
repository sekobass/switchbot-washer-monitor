"""経過時間と観測済み電流から残り時間を推定する。"""

import math
from dataclasses import replace
from statistics import fmean, median

from .model import Estimate, predict as legacy_predict
from .pi_baseline import forecast as pi_forecast, interval_missing
from .spin import SIMPLE_LEGACY, SIMPLE_METHODS, SPIN_METHODS, SimpleRules, SimpleSpinDetector
from .spin import correction, detect, simple_correction
from .spin_learning import learned_correction
from .spin_combined import COMBINED_METHODS, CombinedSpin, combined_base_method

METHODS = ("pi_baseline", "legacy", "short_filtered", "normalized", "classified", "hybrid",
           "duration_median", "survival_median", "phase", *SPIN_METHODS, *COMBINED_METHODS)
BIN_SECONDS = 60
MIN_WAVE_SECONDS = 300


def exclusion(run, rules):
    if run.seconds < rules.min_training_seconds:
        return "below_minimum_duration"
    return None


def pattern(run, rules):
    return "long" if run.seconds >= rules.long_run_seconds else "normal"


def training_before(runs, start):
    return [run for run in runs if run.available_at < start]


def observed_intervals(samples, rules):
    offsets = [(sample.at - samples[0].at).total_seconds() for sample in samples]
    for i, (left, right) in enumerate(zip(samples, samples[1:])):
        short_cadence = (0 < i < len(samples) - 2
                         and 10 <= offsets[i] - offsets[i - 1] <= 30
                         and 10 <= offsets[i + 2] - offsets[i + 1] <= 30)
        yield left, offsets[i], offsets[i + 1], interval_missing(left, right, short_cadence, rules)


def contains_gap(samples, rules):
    return any(sample.amps is None for sample in samples) or any(
        missing for _, _, _, missing in observed_intervals(samples, rules)
    )


def waveform(samples, observed, rules):
    """60秒単位の時間積分。欠測／未完了の区間は比較から外す。"""
    size = int(observed // BIN_SECONDS)
    if not size:
        return ()
    duration = [0.0] * size
    sums = [0.0] * size
    highs = [0.0] * size
    start = samples[0].at
    prefix = tuple(sample for sample in samples if (sample.at - start).total_seconds() <= observed)
    for left, lower, upper, missing in observed_intervals(prefix, rules):
        if missing or lower >= upper:
            continue
        while lower < upper:
            index = int(lower // BIN_SECONDS)
            if index >= size:
                break
            end = min(upper, (index + 1) * BIN_SECONDS)
            seconds = end - lower
            duration[index] += seconds
            sums[index] += left.amps * seconds
            highs[index] += seconds if left.amps >= rules.start_a else 0
            lower = end
    return tuple(
        (sums[i] / seconds / rules.start_a, highs[i] / seconds)
        if seconds >= BIN_SECONDS * 0.8 else None
        for i, seconds in enumerate(duration)
    )


def distances(current, previous):
    pairs = [(a, b) for a, b in zip(current, previous) if a is not None and b is not None]
    if len(pairs) < 3 or len(pairs) < 0.7 * len(current):
        return None
    levels = fmean(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in pairs)
    # 直近の高負荷／低負荷と、観測できた連続区間内の繰り返しを工程の代理指標にする。
    def transitions(values):
        return sum((a[1] >= 0.5) != (b[1] >= 0.5)
                   for a, b in zip(values, values[1:]) if a is not None and b is not None)

    overlap_current = [a if b is not None else None for a, b in zip(current, previous)]
    overlap_previous = [b if a is not None else None for a, b in zip(current, previous)]
    changes = abs(transitions(overlap_current) - transitions(overlap_previous))
    recent = fmean(abs(a[1] - b[1]) for a, b in pairs[-5:])
    return levels, recent + changes / len(pairs)


def estimate(samples, runs, rules, *, elapsed=None, method="hybrid", has_gap=False,
             spin_phase=None):
    if not samples or samples[-1].amps is None:
        return None
    observed = (samples[-1].at - samples[0].at).total_seconds()
    elapsed = max(observed, elapsed) if elapsed is not None else observed
    if method in COMBINED_METHODS:
        train = training_before(runs, samples[0].at)
        machine = CombinedSpin(rules, train, method)
        for sample in samples:
            machine.feed((sample.at - samples[0].at).total_seconds(), sample.amps)
        base = estimate(samples, train, rules, elapsed=elapsed, method=combined_base_method(method), has_gap=has_gap)
        return machine.predict(base, elapsed)[0]
    if method in SPIN_METHODS:
        runs = training_before(runs, samples[0].at)
        base = estimate(samples, runs, rules, elapsed=elapsed, method="hybrid", has_gap=has_gap)
        if method in SIMPLE_METHODS:
            settings = SIMPLE_LEGACY if method == "spin_simple_legacy" else SimpleRules()
            if spin_phase is None:
                detector = SimpleSpinDetector(rules, settings)
                for sample in samples:
                    detector.feed((sample.at - samples[0].at).total_seconds(), sample.amps)
                spin_phase = detector.snapshot()
            if method == "spin_learned":
                return learned_correction(base, spin_phase, observed, elapsed, runs, rules)
            return simple_correction(base, spin_phase, observed, elapsed, rules, settings)
        phase = spin_phase if spin_phase is not None else detect(samples, rules).snapshot()
        return correction(base, phase, observed, elapsed, runs, rules, method=method)[0]
    if method not in ("legacy", "pi_baseline"):
        runs = [run for run in runs if exclusion(run, rules) is None]
    if (method in ("pi_baseline", "short_filtered")
            or method in ("hybrid", "classified", "normalized", "phase")
            and observed < MIN_WAVE_SECONDS):
        value, variant, reason = pi_forecast(samples, runs, rules, elapsed)
        if value is None:
            return None
        if method not in ("pi_baseline", "short_filtered"):
            variant = "survival_median" if variant == "duration" else "pi_waveform"
            if has_gap:
                value = replace(value, confidence="low")
        return replace(value, method=variant, reason=reason)
    if method == "legacy":
        previous = legacy_predict(samples, runs, rules, elapsed=elapsed)
        return previous

    surviving = [run for run in runs if run.seconds > elapsed]
    if not surviving:
        return None
    available = [run.seconds / 60 for run in surviving]
    reference = runs if method == "duration_median" else surviving
    total = median(run.seconds for run in reference) / 60
    used = "duration_median" if method == "duration_median" else "survival_median"
    matches = []
    predicted_pattern = None
    if method not in ("duration_median", "survival_median") and observed >= MIN_WAVE_SECONDS:
        current = waveform(samples, observed, rules)
        candidates = []
        comparison_runs = surviving
        if method == "hybrid":
            # 同じ波形の運転が数分先に終わっていても、別の運転群へ即座に切り替えない。
            comparison_runs = [run for run in runs if run.seconds >= elapsed - 300]
        for run in comparison_runs:
            previous = waveform(run.samples, observed, rules)
            scores = distances(current, previous)
            if scores is None:
                continue
            levels, phases = scores
            score = phases if method == "phase" else levels
            if method == "hybrid":
                score += min(0.6, observed / 2400) * phases
            candidates.append((score, run))
        if candidates:
            groups = {name: [score for score, run in candidates if pattern(run, rules) == name]
                      for name in ("normal", "long")}
            if method in ("classified", "hybrid") and min(map(len, groups.values())) >= 2:
                best = sorted((median(sorted(scores)[:2]), name)
                              for name, scores in groups.items())
                if best[0][0] + 0.2 < best[1][0]:
                    predicted_pattern = best[0][1]
                    candidates = [(score, run) for score, run in candidates
                                  if pattern(run, rules) == predicted_pattern]
            candidates.sort(key=lambda item: item[0])
            matches = candidates[:5]
            if method == "hybrid":
                compatible = [(score, run) for score, run in matches if score <= matches[0][0] + 0.25]
                if len(compatible) >= 2:
                    matches = compatible
            weights = [(0.5 if run.has_gap else 1) / (0.15 + score) for score, run in matches]
            similar_total = sum(run.seconds * weight for (_, run), weight in zip(matches, weights))
            similar_total /= 60 * sum(weights)
            if method == "hybrid":
                score = median(score for score, _ in matches)
                strength = min(1, observed / 600) * min(1, len(matches) / 2) / (1 + score)
                if has_gap or any(run.has_gap for _, run in matches):
                    strength *= 0.5
                total += strength * (similar_total - total)
            else:
                total = similar_total
            used = method

    remaining = max(0, total - elapsed / 60)
    gap = has_gap or contains_gap(samples, rules) or any(
        run.has_gap for _, run in matches
    )
    confident = (len(matches) >= 3 and not gap and median(score for score, _ in matches) <= 0.5
                 and max(available) - min(available) <= 15)
    confidence = "medium" if confident else "low"
    margin = 5 if confident else 10
    lower = max(0, math.floor(min(min(available) - elapsed / 60, remaining) - margin))
    upper = math.ceil(max(max(available) - elapsed / 60, remaining) + margin)
    return Estimate(max(1, round(remaining)), lower, max(1, upper), confidence,
                    used, len(matches), predicted_pattern)
