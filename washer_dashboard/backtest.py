"""実測CSVから復元した運転の予測精度を検証する。"""

from collections import defaultdict
from datetime import timedelta
from statistics import mean, median
import math

from .model import Timeline, iso
from .prediction import METHODS, contains_gap, estimate, exclusion, pattern, training_before
from .spin import SIMPLE_LEGACY, SIMPLE_METHODS, SimpleSpinDetector, SpinDetector, reference_phase
from .spin_learning import duration_report
from .spin_combined import COMBINED_METHODS, CombinedSpin, Decision, combined_base_method
from .spin_eval import detection_summary, finish_detection, sweep


END_TARGETS = {20: 5, 10: 2, 5: 1, 3: 1, 1: 1}
COMPARISON_MINUTES = (10, 5, 3, 1)
END_KEYS = tuple(f"remaining_{minute}m" for minute in END_TARGETS)
TARGETS = {"at_5m": 10, "at_10m": 5, "at_20m": 3, "before_end": 2,
           **{f"remaining_{minute}m": target for minute, target in END_TARGETS.items()}}


def metrics(rows, target=None):
    errors = [abs(item.exact_minutes - actual) for item, actual in rows if item]
    signed = [item.exact_minutes - actual for item, actual in rows if item]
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
    within_one = sum(error <= 1 for error in errors)
    result["within_1m"] = within_one
    result["within_1m_rate_predictions"] = round(within_one / len(errors), 3) if errors else None
    result["within_1m_rate_all_observations"] = round(within_one / len(rows), 3) if rows else None
    if target is not None:
        result["target_absolute_error_minutes"] = target
        result["within_target"] = sum(error <= target for error in errors)
        result["target_rate_all_observations"] = (
            round(result["within_target"] / len(rows), 3) if rows else None
        )
    return result



class ForecastRisk:
    def __init__(self):
        self.early_episodes = 0
        self.early_active = False
        self.previous = None
        self.outside_jumps = []
        self.active_outside = False

    def observe(self, estimate, actual, outside):
        if estimate is None:
            self.previous = None
            self.active_outside = False
            return
        early = estimate.exact_minutes <= 2 and actual >= 5
        if early and not self.early_active:
            self.early_episodes += 1
        self.early_active = early
        if self.previous is not None and (outside or self.active_outside):
            self.outside_jumps.append(abs(estimate.exact_minutes - self.previous))
        self.previous = estimate.exact_minutes
        self.active_outside = outside

    def result(self):
        return {"premature_2m_episodes": self.early_episodes,
                "off_reference_remaining_jump_max_minutes": max(self.outside_jumps, default=None)}


def summarize_risk(rows):
    jumps = [row["off_reference_remaining_jump_max_minutes"] for row in rows
             if row["off_reference_remaining_jump_max_minutes"] is not None]
    return {"runs_with_premature_2m": sum(row["premature_2m_episodes"] > 0 for row in rows),
            "premature_2m_episodes": sum(row["premature_2m_episodes"] for row in rows),
            "off_reference_remaining_jump_max_minutes": max(jumps, default=None)}


def correction_report(events, marks):
    outside = []
    if marks is not None:
        for index, event in enumerate(events):
            stage = event["stage"]
            if stage not in ("high", "stop"):
                continue
            reference, limit = (marks[1], 90) if stage == "stop" else (marks[0], 120)
            if abs(event["anchor_seconds"] - reference) <= limit:
                continue
            # 高負荷補正から停止補正への切り替えは復帰に数えない。
            release = next((event for event in events[index + 1:] if event["stage"] == "fallback"
                            and event["reason"] != "recorded_run_ended"), None)
            outside.append({
                "at": event["at"], "stage": stage,
                "recovery_seconds": release["elapsed_seconds"] - event["elapsed_seconds"] if release else None,
                "recovery_reason": release["reason"] if release else None,
            })
    return {"reference_available": marks is not None, "events": events, "off_reference": outside}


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
    assess_simple = any(method in ("spin_simple", "spin_learned") for method in methods)
    assess_simple_legacy = "spin_simple_legacy" in methods
    combined_methods = [method for method in methods if method in COMBINED_METHODS]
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
        simple_legacy = SimpleSpinDetector(rules, SIMPLE_LEGACY, diagnostics=True) if assess_simple_legacy else None
        machines = tuple(machine for machine in (detector, simple, simple_legacy) if machine is not None)
        combined = {method: CombinedSpin(rules, train, method) for method in combined_methods}
        transitions = {method: [] for method in combined_methods}
        previous_decisions = {}
        checkpoints = {}
        risky = {method: ForecastRisk() for method in methods}
        marks = reference_phase(run, rules) if (combined or any(method in SIMPLE_METHODS for method in methods)) else None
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
                for machine in (*machines, *combined.values()):
                    machine.feed((sample.at - run.start).total_seconds(), sample.amps)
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
            snapshots = {method: simple.snapshot() for method in ("spin_simple", "spin_learned")} if simple else {}
            if simple_legacy:
                snapshots["spin_simple_legacy"] = simple_legacy.snapshot()
            base_methods = {combined_base_method(method) for method in combined}
            bases = {method: estimate(prefix, train, rules, elapsed=elapsed, method=method, has_gap=has_gap)
                     for method in base_methods} if can_predict else {}
            for method in methods:
                result = None
                phase = snapshots.get(method, spin_phase)
                if method in combined:
                    if can_predict:
                        result, decision = combined[method].predict(bases[combined_base_method(method)], elapsed)
                    else:
                        decision = Decision(reason="prediction_unavailable")
                    phase = decision.phase
                    previous = previous_decisions.get(method, Decision())
                    if ((decision.stage, decision.anchor) != (previous.stage, previous.anchor)
                            and (decision.stage != "fallback" or previous.stage != "fallback")):
                        transitions[method].append({
                            "at": iso(when), "elapsed_seconds": elapsed, "stage": decision.stage,
                            "reason": decision.reason, "anchor_seconds": decision.anchor,
                            "predicted_minutes": result.exact_minutes if result else None,
                            "hybrid_minutes": bases["hybrid"].minutes if bases.get("hybrid") else None,
                            "baseline_minutes": bases[combined_base_method(method)].minutes
                                                if bases.get(combined_base_method(method)) else None,
                            "matching_runs": len(decision.duration_candidates),
                        })
                    previous_decisions[method] = decision
                elif can_predict:
                    result = bases[method] if method in bases else estimate(
                        prefix, train, rules, elapsed=elapsed, method=method, has_gap=has_gap, spin_phase=phase
                    )
                outside = (marks is not None and result is not None
                           and (result.method in SIMPLE_METHODS or result.method in COMBINED_METHODS)
                           and phase is not None and phase.name in ("high", "stop")
                           and abs(phase.anchor - (marks[1] if phase.name == "stop" else marks[0]))
                           > (90 if phase.name == "stop" else 120))
                risky[method].observe(result, actual, outside)
                item = result, actual
                estimates[method] = item
                for category in categories:
                    evaluations[method][category].append(item)
                if "overall" in categories:
                    fold[method].append(item)
                    if result:
                        method_counts[method][result.method] += 1
                        predicted_end = elapsed / 60 + result.exact_minutes
                        if method in previous_end:
                            last_end, last_actual = previous_end[method]
                            jump = abs(predicted_end - last_end)
                            jumps[method].append(jump)
                            if actual <= 15 and last_actual <= 15:
                                tail_jumps[method].append(jump)
                        previous_end[method] = predicted_end, actual
                    else:
                        previous_end.pop(method, None)
            for minute in COMPARISON_MINUTES:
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
        for machine in (detector, simple, simple_legacy):
            if machine is None:
                reports.append(None)
                continue
            for sample in run.samples[position:]:
                machine.feed((sample.at - run.start).total_seconds(), sample.amps)
            reports.append(finish_detection(machine, run, rules))
        if sweep_spin:
            sweep_inputs.append((run, cohort, checkpoints))
        for method, decision in previous_decisions.items():
            if decision.stage != "fallback":
                transitions[method].append({
                    "at": iso(run.end), "elapsed_seconds": run.seconds,
                    "stage": "fallback", "reason": "recorded_run_ended",
                    "anchor_seconds": None, "predicted_minutes": None,
                    "hybrid_minutes": None, "matching_runs": 0,
                })
        folds.append({
            "started_at": iso(run.start), "actual_minutes": round(run.seconds / 60, 2),
            "pattern": cohort, "exclusion_reason": exclusion(run, rules),
            "training_runs": len(train),
            "eligible_training_runs": sum(exclusion(item, rules) is None for item in train),
            "training_confirmed_at": [iso(item.confirmed) for item in train],
            "training_available_at": [iso(item.available_at) for item in train],
            "spin_detection": reports[0],
            "spin_simple_detection": reports[1],
            "spin_simple_legacy_detection": reports[2],
            "forecast_risk": {method: risk.result() for method, risk in risky.items()},
            "combined_corrections": {
                method: correction_report(events, marks) for method, events in transitions.items()
            },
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

    def combined_summary(cohort, method):
        reports = [fold["combined_corrections"][method] for fold in folds if fold["pattern"] == cohort]
        delays = [episode["recovery_seconds"] for report in reports for episode in report["off_reference"]
                  if episode["recovery_seconds"] is not None]
        return {
            "labeled_runs": sum(report["reference_available"] for report in reports),
            "off_reference": sum(len(report["off_reference"]) for report in reports),
            "recovered": len(delays),
            "recovery_median_seconds": median(delays) if delays else None,
            "recovery_max_seconds": max(delays, default=None),
        }

    return {
        "runs": len(runs), "evaluated_runs": len(targets), "step_seconds": step,
        "spin_detection": aggregate("spin_detection") if assess_spin else None,
        "spin_simple_detection": aggregate("spin_simple_detection") if assess_simple else None,
        "spin_simple_legacy_detection": aggregate("spin_simple_legacy_detection") if assess_simple_legacy else None,
        "spin_duration_by_cohort": duration_report(targets, rules) if "spin_learned" in methods or combined_methods else None,
        "combined_by_cohort": {cohort: {method: combined_summary(cohort, method)
                                       for method in combined_methods}
                               for cohort in ("normal", "long")},
        "forecast_risk_by_cohort": {
            cohort: {method: summarize_risk(
                [fold["forecast_risk"][method] for fold in folds if fold["pattern"] == cohort]
            ) for method in methods}
            for cohort in ("normal", "long")
        },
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
