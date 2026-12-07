"""実測CSVから復元した運転の予測精度を検証する。"""

from collections import defaultdict
from datetime import timedelta
from statistics import mean, median
import math

from .model import Timeline, iso
from .prediction import METHODS, contains_gap, estimate, exclusion, pattern, training_before
from .spin import SimpleSpinDetector, SpinDetector
from .spin_eval import detection_summary, finish_detection, sweep


END_TARGETS = {20: 5, 10: 2, 5: 1, 3: 1, 1: 1}
END_KEYS = tuple(f"remaining_{minute}m" for minute in END_TARGETS)
TARGETS = {"at_5m": 10, "at_10m": 5, "at_20m": 3, "before_end": 2,
           **{f"remaining_{minute}m": target for minute, target in END_TARGETS.items()}}


def metrics(rows, target=None):
    errors = [abs(item.minutes - actual) for item, actual in rows if item]
    signed = [item.minutes - actual for item, actual in rows if item]
    widths = [item.upper - item.lower for item, _ in rows if item]
    hits = sum(item.lower <= actual <= item.upper for item, actual in rows if item)
    result = {
        "observations": len(rows),
        "predictions": len(errors),
        "availability": round(len(errors) / len(rows), 3) if rows else None,
        "mae_minutes": round(mean(errors), 2) if errors else None,
        "median_absolute_error_minutes": round(median(errors), 2) if errors else None,
        "max_absolute_error_minutes": round(max(errors), 2) if errors else None,
        "overprediction_rate": round(sum(error > 0 for error in signed) / len(signed), 3)
                               if signed else None,
        "underprediction_rate": round(sum(error < 0 for error in signed) / len(signed), 3)
                                if signed else None,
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


def compare(runs, rules, *, step=20, methods=METHODS, recent=None, sweep_spin=False):
    """ウォークフォワード評価。経過時刻と候補履歴を全方式で揃える。"""
    if step <= 0:
        raise ValueError("評価間隔は正の整数が必要です")
    runs = sorted(runs, key=lambda run: run.start)
    evaluations = {method: defaultdict(list) for method in methods}
    common = {method: defaultdict(list) for method in methods}
    paired = {method: defaultdict(lambda: ([], [])) for method in methods if method != "pi_baseline"}
    jumps = {method: [] for method in methods}
    tail_jumps = {method: [] for method in methods}
    assess_spin = any(method in ("spin_adjusted", "spin_90s") for method in methods)
    assess_simple = "spin_simple" in methods
    if sweep_spin and "hybrid" not in methods:
        raise ValueError("閾値比較には hybrid が必要です")
    sweep_inputs = []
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
        for minute, key in zip(END_TARGETS, END_KEYS):
            elapsed = run.seconds - minute * 60
            if elapsed >= 0:
                points.setdefault(elapsed, []).extend((key, f"{cohort}_{key}"))
        detector = SpinDetector(rules, diagnostics=True) if assess_spin else None
        simple = SimpleSpinDetector(rules, diagnostics=True) if assess_simple else None
        checkpoints = {}
        fold_checkpoints = {method: {} for method in methods}
        timeline = Timeline(rules)
        position = 0
        fold = defaultdict(list)
        previous_end = {}
        method_counts = {method: defaultdict(int) for method in methods}
        for elapsed, categories in sorted(points.items()):
            when = run.start + timedelta(seconds=elapsed)
            while position < len(run.samples) and run.samples[position].at <= when:
                sample = run.samples[position]
                timeline.feed(sample)
                if detector is not None:
                    detector.feed((sample.at - run.start).total_seconds(), sample.amps)
                if simple is not None:
                    simple.feed((sample.at - run.start).total_seconds(), sample.amps)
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
            spin_phase = detector.snapshot() if detector is not None else None
            for method in methods:
                result = None
                if can_predict:
                    result = estimate(prefix, train, rules, elapsed=elapsed, method=method,
                                      has_gap=has_gap, spin_phase=simple.snapshot()
                                      if method == "spin_simple" else spin_phase)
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
                            last_end, last_actual = previous_end[method]
                            jump = abs(predicted_end - last_end)
                            jumps[method].append(jump)
                            if actual <= 15 and last_actual <= 15:
                                tail_jumps[method].append(jump)
                        previous_end[method] = predicted_end, actual
                    else:
                        previous_end.pop(method, None)
            for minute in (5, 3, 1):
                key = f"remaining_{minute}m"
                if key in categories:
                    if sweep_spin:
                        checkpoints[minute] = can_predict, estimates["hybrid"][0]
                    for method, item in estimates.items():
                        fold_checkpoints[method][key] = metrics([item], 1)
            if estimates.get("pi_baseline", (None,))[0]:
                for method, groups in paired.items():
                    if estimates[method][0]:
                        for key in categories:
                            if key == "overall" or "remaining_" in key:
                                baseline_rows, improved_rows = groups[key]
                                baseline_rows.append(estimates["pi_baseline"])
                                improved_rows.append(estimates[method])
            if all(result for result, _ in estimates.values()):
                for method, item in estimates.items():
                    for key in categories:
                        common[method][key].append(item)
        reports = []
        for machine in (detector, simple):
            if machine is None:
                reports.append(None)
                continue
            for sample in run.samples[position:]:
                machine.feed((sample.at - run.start).total_seconds(), sample.amps)
            reports.append(finish_detection(machine, run, rules))
        if sweep_spin:
            sweep_inputs.append((run, cohort, checkpoints))
        folds.append({
            "started_at": iso(run.start), "actual_minutes": round(run.seconds / 60, 2),
            "pattern": cohort, "exclusion_reason": exclusion(run, rules),
            "training_runs": len(train),
            "eligible_training_runs": sum(exclusion(item, rules) is None for item in train),
            "training_confirmed_at": [iso(item.confirmed) for item in train],
            "training_available_at": [iso(item.available_at) for item in train],
            "spin_detection": reports[0],
            "spin_simple_detection": reports[1],
            "end_checkpoints": fold_checkpoints,
            "methods": {method: {**metrics(fold[method]), "variants": dict(method_counts[method])}
                        for method in methods},
        })

    categories = ("overall", "short", "normal", "long", "at_5m", "at_10m",
                  "at_20m", "at_30m", "before_end", *END_KEYS,
                  *(f"{cohort}_{key}" for cohort in ("normal", "long", "short") for key in END_KEYS))
    def target(key):
        return TARGETS.get(key.removeprefix("normal_").removeprefix("long_").removeprefix("short_"))

    def aggregate(key):
        reports = [fold[key] for fold in folds if fold["pattern"] != "short" and fold[key]]
        return {**detection_summary(reports),
                "by_cohort": {cohort: detection_summary([fold[key] for fold in folds
                                                        if fold["pattern"] == cohort and fold[key]])
                              for cohort in ("normal", "long")}}

    return {
        "runs": len(runs), "evaluated_runs": len(targets), "step_seconds": step,
        "spin_detection": aggregate("spin_detection") if assess_spin else None,
        "spin_simple_detection": aggregate("spin_simple_detection") if assess_simple else None,
        **({"spin_sweep": list(sweep(sweep_inputs, rules, metrics))} if sweep_spin else {}),
        "pi_baseline_commit": "d2cce2a98854ae43e28a94853d95472836c44350",
        "methods": {
            method: {
                **{key: metrics(evaluations[method][key], target(key)) for key in categories},
                "common_predictions": metrics(common[method]["overall"]),
                "common_end_checkpoints": {
                    key: metrics(common[method][key], target(key)) for key in categories
                    if "remaining_" in key
                },
                "last_15m_jump_max_minutes": round(max(tail_jumps[method]), 2)
                                            if tail_jumps[method] else None,
                "last_15m_jump_median_minutes": round(median(tail_jumps[method]), 2)
                                               if tail_jumps[method] else None,
                "end_time_jump_max_minutes": round(max(jumps[method]), 2) if jumps[method] else None,
                "end_time_jump_median_minutes": round(median(jumps[method]), 2) if jumps[method] else None,
            }
            for method in methods
        },
        "paired_with_pi_baseline": {
            method: {
                "pi_baseline": metrics(groups["overall"][0]),
                method: metrics(groups["overall"][1]),
                "end_checkpoints": {
                    key: {"pi_baseline": metrics(groups[key][0], target(key)),
                          method: metrics(groups[key][1], target(key))}
                    for key in categories if "remaining_" in key
                },
            }
            for method, groups in paired.items() if "pi_baseline" in methods
        },
        "folds": folds,
    }
