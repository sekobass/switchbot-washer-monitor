"""停止候補の診断と閾値の感度分析。すべての設定で同じ代理ラベルを使う。"""

from dataclasses import asdict, replace
from itertools import product
from statistics import mean, median

from .spin import SimpleRules, SimpleSpinDetector, detection_report, simple_correction
from .spin_combined import COMBINED_METHODS


def finish_detection(detector, run, rules):
    before = detection_report(detector, run, rules)
    for sample in run.confirmation_samples or ((run.end_sample,) if run.end_sample else ()):
        detector.feed((sample.at - run.start).total_seconds(), sample.amps)
    after = detection_report(detector, run, rules)
    before["through_confirmation"] = after["stop"]
    before["confirmation_samples"] = len(run.confirmation_samples)
    return before


def detection_summary(reports):
    labeled = [report for report in reports if report["reference_available"]]
    summary = {"proxy_labeled_runs": len(labeled), "unlabeled_runs": len(reports) - len(labeled)}
    for stage in ("start", "stop", "through_confirmation"):
        rows = [report[stage] for report in labeled if report.get(stage) is not None]
        if not rows:
            continue
        delays = [row["delay_seconds"] for row in rows if not row["missed"]]
        missed = [row for row in rows if row["missed"]]
        reasons = {}
        for row in missed:
            for reason in row.get("miss_reasons", ()):
                reasons[reason] = reasons.get(reason, 0) + 1
        recoveries = [event["recovered_after_seconds"] for row in rows
                      for event in row["off_reference_events"]
                      if event["recovered_after_seconds"] is not None]
        summary[stage] = {
            "detected": len(delays), "missed": len(missed),
            "detection_rate": round(len(delays) / len(rows), 3),
            "off_reference": sum(row["off_reference"] for row in rows),
            "recovered": sum(row["recovered"] for row in rows),
            "delay_median_seconds": median(delays) if delays else None,
            "recovery_median_seconds": median(recoveries) if recoveries else None,
            "delay_mean_seconds": round(mean(delays), 1) if delays else None,
            "miss_reasons": reasons,
        }
    return summary


def groups(details, metrics):
    return {
        cohort: {
            "detection": detection_summary([row["detection"] for row in rows]),
            "checkpoints": {f"remaining_{minute}m": metrics(
                [row["checkpoints"][minute] for row in rows if minute in row["checkpoints"]], 1
            ) for minute in (10, 5, 3, 1)},
        }
        for cohort in ("normal", "long")
        for rows in ([row for row in details if row["cohort"] == cohort],)
    }


def sweep(inputs, rules, metrics):
    """81通りの検出を再生し、各結果に3通りの終了予定を適用する。"""
    for high, duration, low, confirm in product(
        (0.8, 0.9, 1.0), (60, 120, 180), (0.15, 0.2, 0.25), (0, 20, 40)
    ):
        settings = SimpleRules(high, duration, low, confirm)
        replays = []
        for run, cohort, checkpoints in inputs:
            if cohort == "short":
                continue
            detector = SimpleSpinDetector(rules, settings, diagnostics=True)
            at = [(sample.at - run.start, sample.amps) for sample in run.samples]
            position = 0
            states = {}
            for minute in sorted(checkpoints, reverse=True):
                elapsed = run.seconds - minute * 60
                while position < len(at) and at[position][0].total_seconds() <= elapsed:
                    delta, amps = at[position]
                    detector.feed(delta.total_seconds(), amps)
                    position += 1
                if position:
                    states[minute] = detector.snapshot(), at[position - 1][0].total_seconds()
            for delta, amps in at[position:]:
                detector.feed(delta.total_seconds(), amps)
            replays.append((run, cohort, checkpoints, states, finish_detection(detector, run, rules)))
        for finish in (60, 90, 120):
            variant = replace(settings, finish_seconds=finish)
            rows = []
            for run, cohort, checkpoints, states, report in replays:
                forecasts = {}
                for minute, (allowed, base) in checkpoints.items():
                    value = None
                    if allowed and minute in states:
                        phase, observed = states[minute]
                        value = simple_correction(base, phase, observed, run.seconds - minute * 60,
                                                  rules, variant)
                    forecasts[minute] = value, minute
                rows.append({"started_at": run.start.isoformat(), "cohort": cohort,
                             "detection": report, "checkpoints": forecasts})
            yield {
                "thresholds": asdict(variant), "groups": groups(rows, metrics),
                "runs": [{"started_at": row["started_at"], "cohort": row["cohort"],
                          "stop": row["detection"]["stop"],
                          "through_confirmation": row["detection"]["through_confirmation"],
                          "reference_reason": row["detection"]["reference_reason"],
                          "checkpoints": {f"remaining_{n}m": metrics([value], 1)
                                          for n, value in row["checkpoints"].items()}}
                         for row in rows],
            }


def format_table(report):
    """Pi Connectの幅でも見切れにくい数値表。"""
    def score(value):
        mae = value.get("mae_minutes")
        return (f"{mae:.2f}/{value['within_1m']}/{value['predictions']}:{value['observations']}"
                if mae is not None else f"-/0/0:{value['observations']}")

    def stop_cell(value):
        if not value or "stop" not in value:
            return "-"
        stop = value["stop"]
        return f"{stop['detected']}/{value['proxy_labeled_runs']}"

    lines = ["MAE(min)/within-1m/predicted:observations, by actual time left",
             "group  method               10m           5m           3m           1m"]
    for group in ("normal", "long"):
        for method, values in report["methods"].items():
            if method not in ("pi_baseline", "hybrid", "spin_adjusted", "spin_90s", "spin_simple",
                              "spin_simple_legacy", "spin_learned", *COMBINED_METHODS):
                continue
            cols = [score(values[f"{group}_remaining_{minute}m"]) for minute in (10, 5, 3, 1)]
            lines.append(f"{group:6} {method:19} " + " ".join(f"{col:>13}" for col in cols))
    lines.extend(("", "Stop detection (before recorded end; proxy labels only)",
                  "group  detector   hit/all  missed  outside  recovered  lag(s)  recover(s)"))
    for group in ("normal", "long"):
        for name, key in (("legacy", "spin_detection"), ("simple old", "spin_simple_legacy_detection"),
                          ("simple", "spin_simple_detection")):
            summaries = report.get(key)
            if not summaries:
                continue
            summary = summaries["by_cohort"][group]
            data = summary.get("stop")
            if data:
                lag = data["delay_median_seconds"]
                lines.append(f"{group:6} {name:10} {stop_cell(summary):>7} {data['missed']:7d}"
                             f" {data['off_reference']:8d} {data['recovered']:10d} {lag!s:>7}"
                             f" {data['recovery_median_seconds']!s:>11}")
    if report.get("spin_duration_by_cohort"):
        lines.extend(("", "Learned spin duration (seconds)", "group  profiles  median  min  max"))
        for group, row in report["spin_duration_by_cohort"].items():
            lines.append(f"{group:6} {row['profile_count']:8} {row['median_spin_seconds']!s:>7}"
                         f" {row['min_spin_seconds']!s:>4} {row['max_spin_seconds']!s:>4}")
    lines.extend(("", "Premature <=2m while >=5m actually left",
                  "group  method                runs  episodes  max outside jump(min)"))
    for group, risks in report["forecast_risk_by_cohort"].items():
        for method in ("hybrid", "spin_simple_legacy", "spin_simple", "spin_learned", *COMBINED_METHODS):
            if method in risks:
                entry = risks[method]
                lines.append(f"{group:6} {method:19} {entry['runs_with_premature_2m']:5}"
                             f" {entry['premature_2m_episodes']:9}"
                             f" {entry['off_reference_remaining_jump_max_minutes']!s:>22}")
    if any(report["combined_by_cohort"].values()):
        lines.extend(("", "Applied corrections outside proxy window",
                      "group  method               outside  recovered  recover(s)"))
        for group, methods in report["combined_by_cohort"].items():
            for method, row in methods.items():
                lines.append(f"{group:6} {method:19} {row['off_reference']:7} {row['recovered']:10}"
                             f" {row['recovery_median_seconds']!s:>11}")
    lines.extend(("", "Run (JST)        group   old     simple  simple through confirmation"))
    for fold in report["folds"]:
        if fold["pattern"] == "short":
            continue
        def mark(key, stage):
            data = fold.get(key)
            result = data and data.get(stage)
            if result is None:
                return "-"
            return "miss" if result["missed"] else f"{result['delay_seconds']:+g}s"
        lines.append(f"{fold['started_at'][:16]:16} {fold['pattern']:7} "
                     f"{mark('spin_detection', 'stop'):7} {mark('spin_simple_detection', 'stop'):7} "
                     f"{mark('spin_simple_detection', 'through_confirmation')}")
    if "spin_sweep" in report:
        lines.extend(("", "Grid: high(A)/high(s)/low(A)/confirm(s)/ETA(s); hit/all; 1m score",
                      "thresholds                  normal hit  normal 1m     long hit  long 1m"))
        for row in report["spin_sweep"]:
            cfg = row["thresholds"]
            key = (f"{cfg['high_a']}/{cfg['high_seconds']}/{cfg['low_a']}/"
                   f"{cfg['confirm_seconds']}/{cfg['finish_seconds']}")
            normal, long = (row["groups"][group] for group in ("normal", "long"))
            lines.append(f"{key:26} {stop_cell(normal['detection']):>10} "
                         f"{score(normal['checkpoints']['remaining_1m']):>10} "
                         f"{stop_cell(long['detection']):>11} "
                         f"{score(long['checkpoints']['remaining_1m']):>10}")
    return "\n".join(lines)
