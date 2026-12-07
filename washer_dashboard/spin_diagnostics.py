"""実測運転で統合予測が採用されない理由を調べる（読み取り専用）。"""

from collections import Counter

from .model import ROOT, CsvHistory, load_settings
from .prediction import pattern, training_before
from .spin_combined import CombinedSpin


def describe(machine):
    phase = machine.detector.snapshot()
    decision = machine.decision
    return f"{phase.name}/{decision.reason}"


def diagnose(runs, rules):
    runs = sorted(runs, key=lambda run: run.start)
    for run in runs:
        if run.seconds < rules.min_training_seconds:
            continue
        train = training_before(runs, run.start)
        machine = CombinedSpin(rules, train, "spin_combined")
        samples = iter(run.samples)
        sample = next(samples, None)
        counts = Counter()
        checkpoints = []
        accepted = Counter()
        history = sum(final is not None for _, (final, _), _ in machine.history)
        for minutes in (5, 3, 1, 0):
            elapsed = run.seconds - minutes * 60
            while sample is not None:
                at = (sample.at - run.start).total_seconds()
                if at > elapsed or at >= run.seconds:
                    break
                machine.feed(at, sample.amps)
                phase = machine.detector.snapshot()
                decision = machine.decision
                if decision.stage != "fallback":
                    accepted[decision.stage] += 1
                if phase.name in ("high", "stop") and at >= run.seconds - 480:
                    counts[describe(machine)] += 1
                sample = next(samples, None)
            if minutes:
                checkpoints.append(f"{minutes}m={describe(machine)}")
        yield (f"{run.start:%m-%d %H:%M} {pattern(run, rules)} "
               f"history={history} high={accepted['high']} stop={accepted['stop']}",
               "  " + " | ".join(checkpoints),
               "  last8m: " + (", ".join(f"{key}:{value}" for key, value in counts.most_common())
                               or "no high/stop observations"))


def main():
    device_id, rules, _, _ = load_settings(ROOT / "config.ini")
    runs = CsvHistory(ROOT / "data", device_id, rules).refresh().runs
    print("Spin diagnostics: high/stop counts are observations, not episodes.")
    print("History uses only runs available before the current run starts.")
    for lines in diagnose(runs, rules):
        print("\n".join(lines))


if __name__ == "__main__":
    main()
