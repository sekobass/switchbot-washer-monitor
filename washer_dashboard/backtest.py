"""実測CSVから復元した運転の予測精度を検証する。"""

from bisect import bisect_right
from collections import defaultdict
from datetime import timedelta
from statistics import mean, median
import math

from .model import iso
from .prediction import METHODS, contains_gap, estimate, exclusion, pattern, training_before


TARGETS = {"at_5m": 10, "at_10m": 5, "at_20m": 3, "before_end": 2}


def metrics(rows, target=None):
    errors = [abs(item.minutes - actual) for item, actual in rows if item]
    widths = [item.upper - item.lower for item, _ in rows if item]
    hits = sum(item.lower <= actual <= item.upper for item, actual in rows if item)
    result = {
        "observations": len(rows),
        "predictions": len(errors),
        "availability": round(len(errors) / len(rows), 3) if rows else None,
        "mae_minutes": round(mean(errors), 2) if errors else None,
        "median_absolute_error_minutes": round(median(errors), 2) if errors else None,
        "max_absolute_error_minutes": round(max(errors), 2) if errors else None,
        "range_coverage": round(hits / len(errors), 3) if errors else None,
        "average_range_width_minutes": round(mean(widths), 2) if widths else None,
    }
    if target is not None:
        result["target_absolute_error_minutes"] = target
        result["within_target"] = sum(error <= target for error in errors)
        result["target_rate_all_observations"] = (
            round(result["within_target"] / len(rows), 3) if rows else None
        )
    return result


def compare(runs, rules, *, step=20, methods=METHODS, recent=None):
    """ウォークフォワード評価。経過時刻と候補履歴を全方式で揃える。"""
    if step <= 0:
        raise ValueError("評価間隔は正の整数が必要です")
    runs = sorted(runs, key=lambda run: run.start)
    evaluations = {method: defaultdict(list) for method in methods}
    common = {method: [] for method in methods}
    jumps = {method: [] for method in methods}
    folds = []
    targets = runs if recent is None else runs[-recent:]
    for run in targets:
        train = training_before(runs, run.start)
        cohort = "short" if exclusion(run, rules) else pattern(run, rules)
        observations = range(0, math.ceil(run.seconds), step)
        points = {elapsed: ["overall", cohort] for elapsed in observations}
        for minute in (5, 10, 20, 30):
            if minute * 60 < run.seconds:
                points.setdefault(minute * 60, []).append(f"at_{minute}m")
        points.setdefault(max(0, math.ceil(run.seconds) - 1), []).append("before_end")
        timestamps = [sample.at for sample in run.samples]
        fold = defaultdict(list)
        previous_end = {}
        for elapsed, categories in sorted(points.items()):
            when = run.start + timedelta(seconds=elapsed)
            count = bisect_right(timestamps, when)
            prefix = run.samples[:count]
            actual = (run.seconds - elapsed) / 60
            has_gap = contains_gap(prefix, rules)
            estimates = {}
            for method in methods:
                result = None
                if prefix and (when - prefix[-1].at).total_seconds() <= rules.max_gap_seconds:
                    result = estimate(prefix, train, rules, elapsed=elapsed, method=method,
                                      has_gap=has_gap)
                item = result, actual
                estimates[method] = item
                for category in categories:
                    evaluations[method][category].append(item)
                if "overall" in categories:
                    fold[method].append(item)
                    if result:
                        predicted_end = elapsed / 60 + result.minutes
                        if method in previous_end:
                            jumps[method].append(abs(predicted_end - previous_end[method]))
                        previous_end[method] = predicted_end
                    else:
                        previous_end.pop(method, None)
            if "overall" in categories and all(result for result, _ in estimates.values()):
                for method, item in estimates.items():
                    common[method].append(item)
        folds.append({
            "started_at": iso(run.start), "actual_minutes": round(run.seconds / 60, 2),
            "pattern": cohort, "exclusion_reason": exclusion(run, rules),
            "training_runs": len(train),
            "eligible_training_runs": sum(exclusion(item, rules) is None for item in train),
            "training_confirmed_at": [iso(item.confirmed) for item in train],
            "methods": {method: metrics(fold[method]) for method in methods},
        })

    categories = ("overall", "short", "normal", "long", "at_5m", "at_10m",
                  "at_20m", "at_30m", "before_end")
    return {
        "runs": len(runs), "evaluated_runs": len(targets), "step_seconds": step,
        "methods": {
            method: {
                **{key: metrics(evaluations[method][key], TARGETS.get(key)) for key in categories},
                "common_predictions": metrics(common[method]),
                "end_time_jump_max_minutes": round(max(jumps[method]), 2) if jumps[method] else None,
                "end_time_jump_median_minutes": round(median(jumps[method]), 2) if jumps[method] else None,
            }
            for method in methods
        },
        "folds": folds,
    }
