"""予測対象の開始前に確定した履歴だけで、一定の時点の予測を検証する。"""

from statistics import mean

from .model import UPDATE_SECONDS, Timeline, forecast, iso


def walk_forward(runs, rules, *, forecaster=forecast):
    folds = []
    for run in sorted(runs, key=lambda item: item.start):
        training = [prior for prior in runs if prior.learned_at < run.start]
        errors = []
        hits = observations = 0
        methods = {"duration": 0, "waveform": 0}
        position = 0
        timeline = Timeline(rules)
        for elapsed in range(UPDATE_SECONDS, int(run.seconds), UPDATE_SECONDS):
            while (position < len(run.samples)
                   and (run.samples[position].at - run.start).total_seconds() <= elapsed):
                timeline.feed(run.samples[position])
                position += 1
            observations += 1
            samples = run.samples[:position]
            if timeline.state not in ("running", "ending"):
                continue
            observed = (samples[-1].at - run.start).total_seconds()
            if elapsed - observed > rules.stale_seconds:
                continue
            estimate, method, _ = forecaster(samples, training, rules, elapsed)
            if estimate is None:
                continue
            actual = (run.seconds - elapsed) / 60
            errors.append(abs(estimate.minutes - actual))
            hits += estimate.lower <= actual <= estimate.upper
            methods[method] += 1
        folds.append({
            "started_at": iso(run.start),
            "actual_minutes": round(run.seconds / 60, 2),
            "training_runs": len(training),
            "observations": observations,
            "predictions": len(errors),
            "methods": methods,
            "mae_minutes": round(mean(errors), 2) if errors else None,
            "range_coverage": round(hits / len(errors), 3) if errors else None,
        })
    return {"runs": len(runs), "evaluation_interval_seconds": UPDATE_SECONDS, "folds": folds}
