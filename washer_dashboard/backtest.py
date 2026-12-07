"""実測CSVから復元した運転の予測精度を検証する。"""

from collections import defaultdict
from datetime import timedelta
from statistics import mean, median
import math

from .model import Timeline, iso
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
    paired = {method: ([], []) for method in methods if method != "pi_baseline"}
    jumps = {method: [] for method in methods}
    folds = []
    targets = runs if recent is None else runs[-recent:]
    for run in targets:
        train = training_before(runs, run.start)
        cohort = "short" if exclusion(run, rules) else pattern(run, rules)
        observations = range(step, math.ceil(run.seconds), step)
        points = {elapsed: ["overall", cohort] for elapsed in observations}
        for minute in (5, 10, 20, 30):
            if minute * 60 < run.seconds:
                points.setdefault(minute * 60, []).append(f"at_{minute}m")
        points.setdefault(max(0, math.ceil(run.seconds) - 1), []).append("before_end")
        timeline = Timeline(rules)
        position = 0
        fold = defaultdict(list)
        previous_end = {}
        method_counts = {method: defaultdict(int) for method in methods}
        for elapsed, categories in sorted(points.items()):
            when = run.start + timedelta(seconds=elapsed)
            while position < len(run.samples) and run.samples[position].at <= when:
                timeline.feed(run.samples[position])
                if position == 0 and timeline.samples:
                    # 完了履歴に採用された運転は開始が検証済み。
                    timeline.start_verified = timeline.verified_run = True
                position += 1
            prefix = timeline.samples
            can_predict = (timeline.state in ("running", "ending") and timeline.verified_run
                           and not timeline.is_stale(when))
            actual = (run.seconds - elapsed) / 60
            has_gap = contains_gap(prefix, rules)
            estimates = {}
            for method in methods:
                result = None
                if can_predict:
                    result = estimate(prefix, train, rules, elapsed=elapsed, method=method,
                                      has_gap=has_gap)
                item = result, actual
                estimates[method] = item
                for category in categories:
                    evaluations[method][category].append(item)
                if "overall" in categories:
                    fold[method].append(item)
                    if result:
                        method_counts[method][result.method] += 1
                        predicted_end = elapsed / 60 + result.minutes
                        if method in previous_end:
                            jumps[method].append(abs(predicted_end - previous_end[method]))
                        previous_end[method] = predicted_end
                    else:
                        previous_end.pop(method, None)
            if "overall" in categories and estimates.get("pi_baseline", (None,))[0]:
                for method, (baseline_rows, improved_rows) in paired.items():
                    if estimates[method][0]:
                        baseline_rows.append(estimates["pi_baseline"])
                        improved_rows.append(estimates[method])
            if "overall" in categories and all(result for result, _ in estimates.values()):
                for method, item in estimates.items():
                    common[method].append(item)
        folds.append({
            "started_at": iso(run.start), "actual_minutes": round(run.seconds / 60, 2),
            "pattern": cohort, "exclusion_reason": exclusion(run, rules),
            "training_runs": len(train),
            "eligible_training_runs": sum(exclusion(item, rules) is None for item in train),
            "training_confirmed_at": [iso(item.confirmed) for item in train],
            "training_available_at": [iso(item.available_at) for item in train],
            "methods": {method: {**metrics(fold[method]), "variants": dict(method_counts[method])}
                        for method in methods},
        })

    categories = ("overall", "short", "normal", "long", "at_5m", "at_10m",
                  "at_20m", "at_30m", "before_end")
    return {
        "runs": len(runs), "evaluated_runs": len(targets), "step_seconds": step,
        "pi_baseline_commit": "d2cce2a98854ae43e28a94853d95472836c44350",
        "methods": {
            method: {
                **{key: metrics(evaluations[method][key], TARGETS.get(key)) for key in categories},
                "common_predictions": metrics(common[method]),
                "end_time_jump_max_minutes": round(max(jumps[method]), 2) if jumps[method] else None,
                "end_time_jump_median_minutes": round(median(jumps[method]), 2) if jumps[method] else None,
            }
            for method in methods
        },
        "paired_with_pi_baseline": {
            method: {"pi_baseline": metrics(baseline), method: metrics(improved)}
            for method, (baseline, improved) in paired.items() if "pi_baseline" in methods
        },
        "folds": folds,
    }
