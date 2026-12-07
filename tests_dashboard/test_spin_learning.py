import unittest

from test_spin import dataset, make_run, prefix
from washer_dashboard.backtest import compare
from washer_dashboard.model import Estimate, Rules
from washer_dashboard.prediction import estimate
from washer_dashboard.spin import SIMPLE_LEGACY, SimpleSpinDetector, simple_correction
from washer_dashboard.spin_learning import learned_correction, profile
from washer_dashboard.spin_eval import format_table


def state(run, elapsed, rules, settings=None):
    detector = SimpleSpinDetector(rules, settings) if settings else SimpleSpinDetector(rules)
    for sample in prefix(run, elapsed):
        detector.feed((sample.at - run.start).total_seconds(), sample.amps)
    return detector.snapshot()


class SpinLearningTest(unittest.TestCase):
    def setUp(self):
        self.rules = Rules()
        self.base = Estimate(15, 8, 20, "low")

    def test_new_and_old_confirmation_and_eta(self):
        run = make_run(1)
        stop = run.seconds - 120
        self.assertEqual(state(run, stop, self.rules).name, "stop")
        self.assertNotEqual(state(run, stop, self.rules, SIMPLE_LEGACY).name, "stop")
        result = simple_correction(self.base, state(run, stop + 60, self.rules),
                                   stop + 60, stop + 60, self.rules)
        self.assertEqual(result.minutes, 1)

    def test_profile_reports_onset_and_prefix_only_after_120_seconds(self):
        run = make_run(2, 42)
        spin = profile(run, self.rules)
        self.assertEqual((spin.start, spin.duration, spin.tail), (2100, 300, 120))
        self.assertGreaterEqual(spin.features_at(120)[2], 2.4)
        self.assertNotEqual(state(run, spin.start + 100, self.rules).name, "high")
        phase = state(run, spin.start + 120, self.rules)
        self.assertEqual((phase.name, phase.anchor, phase.at), ("high", spin.start, spin.start + 120))
        self.assertAlmostEqual(phase.mean, spin.features_at(120)[0])

    def test_two_past_matches_adjust_but_future_and_one_do_not(self):
        current = make_run(3)
        elapsed = current.seconds - 300
        observations = prefix(current, elapsed)
        past = [make_run(0), make_run(1)]
        corrected = estimate(observations, past + [make_run(4)], self.rules, method="spin_learned")
        self.assertEqual((corrected.minutes, corrected.method), (5, "spin_learned"))
        single = estimate(observations, [past[0], make_run(4)], self.rules, method="spin_learned")
        self.assertNotEqual(single.method, "spin_learned")
        self.assertIsNone(estimate(observations, [make_run(4)], self.rules, method="spin_learned"))

    def test_rinse_guard_and_long_profile_matches(self):
        long = make_run(4, 75, long=True, rinse=True)
        early_rinse = 1300
        historical = [make_run(0, 74, long=True), make_run(1, 76, long=True)]
        self.assertIs(learned_correction(self.base, state(long, early_rinse, self.rules),
                                         early_rinse, early_rinse, historical, self.rules), self.base)
        elapsed = long.seconds - 300
        result = learned_correction(self.base, state(long, elapsed, self.rules), elapsed, elapsed,
                                    historical, self.rules)
        self.assertEqual((result.method, result.minutes), ("spin_learned", 5))

    def test_report_checkpoints_risk_and_cohort_durations(self):
        report = compare(dataset()[:5], self.rules, methods=(
            "pi_baseline", "hybrid", "spin_simple_legacy", "spin_simple", "spin_learned"
        ))
        self.assertEqual(report["spin_duration_by_cohort"]["normal"]["median_spin_seconds"], 300)
        self.assertEqual(report["spin_duration_by_cohort"]["long"]["median_spin_seconds"], 900)
        risk = report["forecast_risk_by_cohort"]["normal"]
        self.assertGreater(risk["spin_simple"]["runs_with_premature_2m"], 0)
        self.assertLess(risk["spin_learned"]["runs_with_premature_2m"],
                        risk["spin_simple"]["runs_with_premature_2m"])
        checkpoints = report["methods"]["spin_learned"]["normal_remaining_10m"]
        self.assertIn("within_1m_rate_all_observations", checkpoints)
        self.assertIn("spin_learned", format_table(report))
