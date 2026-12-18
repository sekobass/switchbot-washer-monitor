import unittest
from dataclasses import replace

from test_spin import dataset, make_run, prefix
from washer_dashboard.backtest import compare
from washer_dashboard.model import Estimate, Rules, Sample, Timeline, load_settings
from washer_dashboard.prediction import estimate
from washer_dashboard.spin_combined import COMBINED_METHODS, CombinedSpin, Decision
from washer_dashboard.spin_learning import duration_report, profile
from washer_dashboard.spin_eval import format_table


class CombinedSpinTest(unittest.TestCase):
    def setUp(self):
        self.rules = Rules()
        self.base = Estimate(15, 8, 20, "low")
        self.runs = [make_run(0), make_run(1)]
        self.current = make_run(3)

    def state(self, elapsed, method="spin_combined", runs=None, current=None):
        current = current or self.current
        machine = CombinedSpin(self.rules, self.runs if runs is None else runs, method)
        for sample in prefix(current, elapsed):
            machine.feed((sample.at - current.start).total_seconds(), sample.amps)
        return machine

    def test_qualifies_at_60_90_120_without_moving_start_anchor(self):
        # 60秒と120秒は観測時点、90秒は次の20秒観測で成立。
        start = profile(self.current, self.rules).start
        for method, seconds in COMBINED_METHODS.items():
            with self.subTest(method=method):
                previous = self.state(start + seconds - 1, method)
                self.assertEqual(previous.decision.stage, "fallback")
                at = start + (seconds + 19) // 20 * 20
                current = self.state(at, method)
                result, decision = current.predict(self.base, at)
                self.assertEqual((decision.stage, decision.anchor, result.method), ("high", start, method))

    def test_trusted_high_switch_to_stop_anchor_and_short_pulse(self):
        stop = self.current.seconds - 120
        machine = self.state(stop)
        value, decision = machine.predict(self.base, stop)
        self.assertEqual((decision.reason, value.minutes), ("trusted_spin_stopped", 2))
        machine.feed(stop + 20, 1.0)
        machine.feed(stop + 40, 0.15)
        self.assertEqual(machine.predict(self.base, stop + 40)[1].stage, "stop")
        for seconds in (60, 80, 100):
            machine.feed(stop + seconds, 0.5)
        result, decision = machine.predict(self.base, stop + 100)
        self.assertEqual(decision.reason, "sustained_load_resumed")
        self.assertIs(result, self.base)

    def test_independent_stop_and_stale_and_gap(self):
        stop = self.current.seconds - 120
        machine = self.state(stop - 20)
        machine.trusted = None
        machine.feed(stop, 0.15)
        self.assertEqual(machine.decision.reason, "independent_stop_with_matching_history")
        self.assertEqual(machine.predict(self.base, stop + 91)[1].reason, "observation_stale")
        machine.feed(stop + 20, None)
        self.assertIs(machine.predict(self.base, stop + 20)[0], self.base)

    def test_early_rinse_guard_and_expiry(self):
        current = make_run(3, rinse=True)
        at = 1300
        machine = self.state(at, current=current, runs=[make_run(i, rinse=True) for i in (0, 1)])
        self.assertIs(machine.predict(self.base, at)[0], self.base)
        stop = self.current.seconds - 120
        machine = self.state(stop)
        for seconds in range(20, 181, 20):
            machine.feed(stop + seconds, 0.15)
        self.assertEqual(machine.decision, Decision(reason="stop_forecast_expired"))

    def test_extended_spin_flag_and_long_history_supported(self):
        long = make_run(4, 80, long=True)
        at = long.seconds - 300
        machine = self.state(at, current=long, runs=[make_run(0, 79, long=True),
                                                    make_run(1, 81, long=True)])
        self.assertEqual(machine.predict(self.base, at)[1].stage, "high")
        item = duration_report([long], self.rules)["long"]["profiles"][0]
        self.assertTrue(item["extended_plateau_review"])
        self.assertFalse(item["combined_normal_eligible"])

    def test_only_prior_completed_history_and_report(self):
        at = self.current.seconds - 180
        observation = prefix(self.current, at)
        pending = replace(make_run(2), learned_at=self.current.start)
        value = estimate(observation, [self.runs[0], pending, make_run(4)], self.rules,
                         method="spin_combined")
        self.assertNotEqual(value.method, "spin_combined")
        report = compare(dataset()[:6], self.rules, methods=("hybrid", *COMBINED_METHODS))
        self.assertIn("spin_combined_60", format_table(report))
        folds = report["folds"]
        self.assertEqual(folds[0]["combined_corrections"]["spin_combined"]["events"], [])
        self.assertTrue(any(fold["combined_corrections"]["spin_combined"]["events"] for fold in folds[1:]))
        self.assertIn("recovery_median_seconds", report["combined_by_cohort"]["normal"]["spin_combined"])


    def test_practical_ignores_shape_but_rejects_early_intermediate_stop(self):
        # 過去例の電流値が異なっても、最終工程の時刻と長さを使う。
        current = make_run(3, rinse=True)
        current = replace(current, samples=tuple(
            replace(sample, amps=sample.amps + 0.5) if sample.amps >= 0.9 else sample
            for sample in current.samples))
        history = [make_run(i, rinse=True) for i in (0, 1)]
        early = self.state(1300, "spin_practical", runs=history, current=current)
        self.assertEqual(early.decision.stage, "fallback")
        stop = current.seconds - 120
        high = self.state(stop - 60, "spin_practical", runs=history, current=current)
        self.assertEqual(high.decision.stage, "high")
        machine = self.state(stop, "spin_practical", runs=history, current=current)
        result, decision = machine.predict(self.base, stop)
        self.assertEqual((decision.stage, result.minutes), ("stop", 2))
        for seconds in (20, 40, 60):
            machine.feed(stop + seconds, 0.5)
        self.assertIs(machine.predict(self.base, stop + 60)[0], self.base)

    def test_practical_extended_high_waits_for_stop(self):
        current = make_run(3, 80, long=True)
        stop = current.seconds - 120
        high = self.state(stop - 60, "spin_practical", current=current)
        self.assertEqual(high.decision.stage, "fallback")
        machine = self.state(stop, "spin_practical", current=current)
        result, decision = machine.predict(self.base, stop)
        self.assertEqual((decision.stage, result.minutes), ("stop", 2))

    def test_practical_needs_two_prior_profiles(self):
        stop = self.current.seconds - 120
        machine = self.state(stop, "spin_practical", runs=self.runs[:1])
        self.assertEqual(machine.decision.stage, "fallback")


    def test_practical_live_matches_backtest_estimator_and_does_not_finish_early(self):
        from datetime import timedelta

        rules = replace(self.rules, prediction_method="spin_practical")
        timeline = Timeline(rules)
        timeline.runs = list(self.runs)
        run = self.current
        timeline.feed(Sample(run.start - timedelta(seconds=20), 0.0))
        stop = run.seconds - 120
        for sample in prefix(run, stop + 100):
            timeline.feed(sample)
        now = timeline.last.at
        result = timeline.status(now)
        expected = estimate(timeline.samples, timeline.runs, rules,
                            elapsed=(now - run.start).total_seconds(),
                            method="spin_practical")
        self.assertEqual(result["remaining_minutes"], expected.minutes)
        self.assertEqual(result["prediction_variant"], "spin_practical")
        self.assertEqual(result["spin"]["stage"], "stop")
        self.assertTrue(result["spin"]["applied"])
        self.assertEqual(result["state"], "running")
        self.assertEqual(len(timeline.runs), 2)
        self.assertFalse(timeline.status(now + timedelta(seconds=151))["spin"]["applied"])

    def test_median_mode_retains_final_spin_detection_and_rejects_intermediate_spin(self):
        run = make_run(3, rinse=True)
        history = [make_run(i, rinse=True) for i in (0, 1)]
        mode = "spin_practical_median"
        rules = replace(self.rules, prediction_method=mode)
        for elapsed in (300, 1300, run.seconds - 180, run.seconds - 120):
            with self.subTest(elapsed=elapsed):
                samples = prefix(run, elapsed)
                original = self.state(elapsed, "spin_practical", runs=history, current=run)
                revised = self.state(elapsed, mode, runs=history, current=run)
                self.assertEqual((original.decision.stage, original.decision.reason, original.decision.anchor),
                                 (revised.decision.stage, revised.decision.reason, revised.decision.anchor))
                if revised.decision.stage == "fallback":
                    expected = estimate(samples, history, rules, elapsed=elapsed,
                                        method="survival_median")
                    self.assertEqual(estimate(samples, history, rules, elapsed=elapsed,
                                              method=mode), expected)
                else:
                    old_value, _ = original.predict(self.base, elapsed)
                    new_value, _ = revised.predict(self.base, elapsed)
                    self.assertEqual(new_value.method, mode)
                    self.assertLessEqual(new_value.exact_minutes, old_value.exact_minutes)
        self.assertEqual(self.state(1300, mode, runs=history, current=run).decision.stage,
                         "fallback")
        self.assertEqual(self.state(run.seconds - 180, mode, runs=history,
                                    current=run).decision.stage, "high")
        stop = run.seconds - 120
        machine = self.state(stop, mode, runs=history, current=run)
        self.assertEqual(machine.predict(self.base, stop)[0].remaining_seconds, 30)
        self.assertEqual(machine.predict(self.base, stop + 20)[0].remaining_seconds, 10)
        self.assertEqual(machine.predict(self.base, stop + 30)[0].remaining_seconds, 0)
        self.assertEqual(machine.decision.stage, "stop")
        for seconds in (20, 40, 60):
            machine.feed(stop + seconds, 0.5)
        self.assertIs(machine.predict(self.base, stop + 60)[0], self.base)

    def test_median_mode_live_estimator_and_backtest(self):
        from datetime import timedelta

        mode = "spin_practical_median"
        rules = replace(self.rules, prediction_method=mode)
        timeline = Timeline(rules)
        timeline.runs = list(self.runs)
        run = self.current
        timeline.feed(Sample(run.start - timedelta(seconds=20), 0.0))
        for sample in prefix(run, run.seconds - 20):
            timeline.feed(sample)
        now = timeline.last.at
        value = estimate(timeline.samples, timeline.runs, rules,
                         elapsed=(now - run.start).total_seconds(), method=mode)
        status = timeline.status(now)
        self.assertEqual(status["remaining_minutes"], value.minutes)
        self.assertEqual(status["remaining_seconds"], 0)
        self.assertEqual(status["prediction_variant"], mode)
        self.assertTrue(status["spin"]["applied"])
        self.assertEqual(status["state"], "running")
        report = compare(dataset()[:4], rules, step=60,
                         methods=("spin_practical", mode))
        self.assertIn(mode, report["methods"])
        self.assertIn(mode, report["folds"][-1]["combined_corrections"])

    def test_practical_settings_opt_in(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as folder:
            path = Path(folder) / "config.ini"
            path.write_text("[monitor]\ndevice_id = test\n[dashboard]\nprediction_method = spin_practical\n", encoding="utf-8")
            self.assertEqual(load_settings(path)[1].prediction_method, "spin_practical")
            path.write_text("[monitor]\ndevice_id = test\n[dashboard]\nprediction_method = spin_practical_median\n", encoding="utf-8")
            self.assertEqual(load_settings(path)[1].prediction_method, "spin_practical_median")
