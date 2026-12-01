"""各運転を1件ずつ除外して、運転中の推定を再現する。"""

from statistics import mean

from .model import iso, predict


def leave_one_out(runs, rules):
    folds = []
    for index, held_out in enumerate(runs):
        training = runs[:index] + runs[index + 1:]
        errors = []
        hits = 0
        observations = 0
        for position, sample in enumerate(held_out.samples, start=1):
            elapsed = (sample.at - held_out.start).total_seconds()
            if elapsed < 120:
                continue
            observations += 1
            estimate = predict(held_out.samples[:position], training, rules)
            if estimate is None:
                continue
            actual = (held_out.seconds - elapsed) / 60
            errors.append(abs(estimate.minutes - actual))
            hits += estimate.lower <= actual <= estimate.upper
        folds.append({
            "started_at": iso(held_out.start),
            "actual_minutes": round(held_out.seconds / 60, 2),
            "training_runs": len(training),
            "observations": observations,
            "predictions": len(errors),
            "mae_minutes": round(mean(errors), 2) if errors else None,
            "range_coverage": round(hits / len(errors), 3) if errors else None,
        })
    return {"runs": len(runs), "folds": folds}
