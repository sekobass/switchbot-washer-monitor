import unittest
from dataclasses import replace
from datetime import timedelta

from test_spin import make_run
from washer_dashboard.backtest import compare
from washer_dashboard.model import Estimate, Rules
from washer_dashboard.spin import SIMPLE_LEGACY, SimpleRules, SimpleSpinDetector, SpinDetector, simple_correction
from washer_dashboard.spin_eval import finish_detection, format_table


class SimpleSpinTest(unittest.TestCase):
    def setUp(self):
        self.rules = Rules()

    def detector(self, step=20, settings=SIMPLE_LEGACY):
        machine = SimpleSpinDetector(self.rules, settings, diagnostics=True)
        for at in range(0, 120, step):
            machine.feed(at, 1.05)
        machine.feed(120, 0.19)
        return machine

    def test_stop_without_start_candidate_at_20_and_60_second_cadence(self):
        for step in (20, 60):
            with self.subTest(step=step):
                machine = self.detector(step)
                self.assertEqual(machine.phase.name, "normal")
                machine.feed(120 + step, 0.19)
                self.assertEqual((machine.phase.name, machine.phase.anchor), ("stop", 120))
                estimate = simple_correction(None, machine.phase, 120 + step, 120 + step, self.rules, SIMPLE_LEGACY)
                self.assertEqual(estimate.minutes, 1 if step == 20 else 0)

    def test_seconds_control_confirmation_and_high_requirement(self):
        instant = self.detector(settings=replace(SimpleRules(), confirm_seconds=0))
        self.assertEqual(instant.phase.name, "stop")
        delayed = self.detector(settings=replace(SimpleRules(), confirm_seconds=40))
        delayed.feed(140, 0.19)
        self.assertNotEqual(delayed.phase.name, "stop")
        delayed.feed(160, 0.19)
        self.assertEqual(delayed.phase.name, "stop")
        longer = self.detector(settings=replace(SimpleRules(), high_seconds=180))
        longer.feed(180, 0.19)
        self.assertEqual(longer.phase.name, "normal")
        self.assertIn((120, "high_duration_too_short"), longer.checks)

    def test_error_breaks_low_confirmation_and_new_plateau_can_qualify(self):
        machine = self.detector()
        machine.feed(140, None)
        machine.feed(160, 0.14)
        self.assertEqual(machine.phase.name, "normal")
        for at in range(180, 300, 20):
            machine.feed(at, 1.05)
        machine.feed(300, 0.19)
        machine.feed(320, 0.19)
        self.assertEqual(machine.phase.name, "stop")

    def test_short_continuation_keeps_correction_but_sustained_restart_clears(self):
        machine = self.detector()
        machine.feed(140, 0.19)
        machine.feed(160, 1.1)
        machine.feed(180, 0.19)
        self.assertEqual(machine.phase.name, "stop")
        for at in (200, 220, 240, 260):
            machine.feed(at, 1.1)
        self.assertEqual(machine.phase.reason, "sustained_high_resumed")
        base = Estimate(8, 4, 12, "low")
        self.assertIs(simple_correction(base, machine.phase, 260, 260, self.rules), base)

    def test_legacy_miss_explained_and_post_end_stop_counts_separately(self):
        run = make_run(0)
        # Current remains high until the first low point at the recorded end.
        last = run.seconds - 120
        samples = tuple(replace(sample, amps=1.1)
                        if (sample.at - run.start).total_seconds() >= last else sample
                        for sample in run.samples)
        tail = tuple(replace(run.end_sample, at=run.end + timedelta(seconds=t)) for t in (0, 20, 40))
        run = replace(run, samples=samples, confirmation_samples=tail)
        for machine in (SpinDetector(self.rules, diagnostics=True),
                        SimpleSpinDetector(self.rules, diagnostics=True)):
            for sample in run.samples:
                machine.feed((sample.at - run.start).total_seconds(), sample.amps)
            result = finish_detection(machine, run, self.rules)
            self.assertTrue(result["stop"]["missed"])
            self.assertIn("first_reference_low_at_recorded_end", result["stop"]["miss_reasons"])
            self.assertFalse(result["through_confirmation"]["missed"])

    def test_old_start_gates_identify_failure_at_reference(self):
        run = make_run(0)
        # A preceding 0.8A plateau fails the legacy low precursor, but the high-to-low drop remains.
        last = run.seconds - 420
        samples = tuple(replace(sample, amps=0.8) if (sample.at - run.start).total_seconds() < last
                        else sample for sample in run.samples)
        report = compare([replace(run, samples=samples)], self.rules,
                         methods=("hybrid", "spin_adjusted", "spin_simple"))
        fold = report["folds"][0]
        self.assertIn("start_missing_low_precursor", fold["spin_detection"]["stop"]["miss_reasons"])
        self.assertFalse(fold["spin_simple_detection"]["stop"]["missed"])

    def test_full_sweep_against_same_checkpoints_excludes_short_from_cohorts(self):
        report = compare([make_run(0), make_run(1, 3), make_run(2, 75, long=True)], self.rules,
                         methods=("hybrid", "spin_adjusted", "spin_simple"), sweep_spin=True)
        self.assertEqual(len(report["spin_sweep"]), 243)
        default = next(row for row in report["spin_sweep"] if row["thresholds"] == {
            "high_a": 0.9, "high_seconds": 120, "low_a": 0.2, "confirm_seconds": 0, "finish_seconds": 120,
        })
        self.assertEqual([row["cohort"] for row in default["runs"]], ["normal", "long"])
        for group in ("normal", "long"):
            self.assertEqual(default["groups"][group]["checkpoints"]["remaining_1m"],
                             report["methods"]["spin_simple"][f"{group}_remaining_1m"])
        self.assertIn("thresholds", format_table(report))
        self.assertIn("simple through confirmation", format_table(report))
