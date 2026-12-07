import unittest
from dataclasses import replace
from datetime import datetime, timedelta

from washer_dashboard.backtest import compare
from washer_dashboard.model import Estimate, Rules, Run, Sample, Timeline
from washer_dashboard.prediction import estimate
from washer_dashboard.spin import SpinDetector, correction, detect, detection_report, reference_phase
from washer_monitor.storage import JST

ZERO = datetime(2026, 12, 1, tzinfo=JST)
METHODS = ("pi_baseline", "hybrid", "duration_median", "survival_median",
           "phase", "spin_adjusted", "spin_90s")


def make_run(index, minutes=42, *, step=20, long=False, rinse=False, pulses=False, mixed=False):
    start = ZERO + timedelta(hours=index * 3)
    end = minutes * 60
    stop = end - 120
    spin = stop - (900 if long else 300)
    times = range(0, end, step) if not mixed else [*range(0, 1200, 60), *range(1200, end, 20)]
    samples = []
    for seconds in times:
        amps = 0.3 + 0.12 * (seconds // 120 % 2)
        if seconds == 0:
            amps = 0.8
        if rinse and 1080 <= seconds < 1260:
            amps = 1.15
        elif rinse and 1260 <= seconds < 1320:
            amps = 0.15
        if spin <= seconds < stop:
            amps = 2.4 if seconds == spin else (1.05 if long else 1.2)
        elif seconds >= stop:
            amps = 1.1 if pulses and seconds == stop + 60 else 0.15
        samples.append(Sample(start + timedelta(seconds=seconds), amps))
    ended = start + timedelta(seconds=end)
    return Run(start, ended, ended + timedelta(minutes=5), tuple(samples), False,
               ended + timedelta(minutes=7), Sample(ended, 0.1))


def dataset():
    return [make_run(i, minutes, step=step, long=minutes >= 60, rinse=i % 2 == 0,
                     pulses=i % 3 == 0 and step == 20, mixed=i == 5)
            for i, (minutes, step) in enumerate(
                ((39, 60), (44, 60), (72, 20), (47, 20), (40, 20),
                 (45, 20), (85, 20), (42, 20), (76, 20), (48, 20))
            )]


def prefix(run, seconds):
    return tuple(sample for sample in run.samples if (sample.at - run.start).total_seconds() <= seconds)


class SpinTest(unittest.TestCase):
    def setUp(self):
        self.rules = Rules()
        self.base = Estimate(10, 5, 20, "low")

    def test_normal_rises_then_holds_and_stops(self):
        run = make_run(1)
        start, stop = reference_phase(run, self.rules)
        self.assertEqual(detect(prefix(run, start), self.rules).phase.name, "start")
        self.assertEqual(detect(prefix(run, start + 120), self.rules).phase.name, "high")
        detector = detect(run.samples, self.rules)
        self.assertEqual(detector.phase.name, "stop")
        report = detection_report(detector, run, self.rules)
        self.assertEqual(report["stop"]["anchor_elapsed_seconds"], stop)
        self.assertEqual(report["stop"]["delay_seconds"], 40)

    def test_long_constant_current_needs_transition_and_insufficient_alignment_keeps_baseline(self):
        plateau = SpinDetector(self.rules)
        for seconds in range(0, 4000, 20):
            plateau.feed(seconds, 1.05)
        self.assertEqual(plateau.phase.name, "normal")
        current = make_run(4, 85, long=True)
        elapsed = current.seconds - 300
        phase = detect(prefix(current, elapsed), self.rules).snapshot()
        self.assertEqual(phase.name, "high")
        self.assertEqual(correction(self.base, phase, elapsed, elapsed, [make_run(0), make_run(1)],
                                    self.rules, method="spin_adjusted"), (self.base, 0))

    def test_intermediate_rinse_recovers_to_history_before_final_spin(self):
        run = make_run(3, rinse=True)
        interim = detect(prefix(run, 1300), self.rules)
        self.assertEqual(interim.phase.name, "stop")
        later = detect(prefix(run, 1400), self.rules)
        self.assertEqual(later.phase.name, "normal")
        report = detection_report(detect(run.samples, self.rules), run, self.rules)
        self.assertEqual((report["start"]["off_reference"], report["start"]["recovered"]), (1, 1))
        self.assertEqual((report["stop"]["off_reference"], report["stop"]["recovered"]), (1, 1))
        self.assertFalse(report["stop"]["missed"])

    def test_sustained_resumption_returns_to_high_but_motor_pulse_does_not(self):
        run = make_run(0, pulses=True)
        self.assertEqual(detect(run.samples, self.rules).phase.name, "stop")
        stop = run.seconds - 120
        detector = detect(prefix(run, stop + 40), self.rules)
        for at in (stop + 60, stop + 80, stop + 100, stop + 120):
            detector.feed(at, 1.1)
        self.assertEqual(detector.phase.name, "high")
        self.assertEqual(detector.phase.reason, "spin_resumed")

    def test_mixed_cadences_and_detection_lag(self):
        for step, mixed, lag in ((20, False, 40), (60, False, 60), (60, True, 40)):
            run = make_run(1, step=step, mixed=mixed)
            report = detection_report(detect(run.samples, self.rules), run, self.rules)
            self.assertFalse(report["start"]["missed"])
            self.assertEqual(report["stop"]["delay_seconds"], lag)

    def test_error_and_implicit_missing_row_reset_without_a_stop(self):
        run = make_run(0)
        stop = run.seconds - 120
        detector = detect(prefix(run, stop - 20), self.rules)
        self.assertEqual(detector.phase.name, "high")
        detector.feed(stop, None)
        detector.feed(stop + 20, 0.15)
        self.assertTrue(detector.phase.gap)
        self.assertEqual(detector.phase.name, "normal")
        implicit = detect(prefix(run, stop - 20), self.rules)
        implicit.feed(stop + 20, 0.15)
        implicit.feed(stop + 40, 0.15)
        self.assertEqual(implicit.phase.name, "normal")
        self.assertTrue(implicit.phase.gap)

    def test_no_training_and_90_second_stop_baseline_counts_detection_delay(self):
        run = make_run(1)
        stop = run.seconds - 120
        elapsed = stop + 40
        phase = detect(prefix(run, elapsed), self.rules).snapshot()
        self.assertEqual(correction(self.base, phase, elapsed, elapsed, [], self.rules,
                                    method="spin_adjusted"), (self.base, 0))
        fallback, count = correction(self.base, phase, elapsed, elapsed, [], self.rules, method="spin_90s")
        self.assertEqual((fallback.minutes, fallback.confidence, count), (1, "low", 0))
        late, _ = correction(self.base, phase, elapsed, stop + 100, [], self.rules, method="spin_90s")
        self.assertEqual(late.minutes, 0)

    def test_training_uses_prior_runs_only_for_real_time_and_backtest(self):
        current = make_run(2)
        elapsed = current.seconds - 60
        observed = prefix(current, elapsed)
        self.assertIsNone(estimate(observed, [current, make_run(3)], self.rules, method="spin_adjusted"))
        valid = make_run(0)
        value = estimate(observed, [valid, make_run(3)], self.rules, method="spin_adjusted")
        self.assertEqual((value.method, value.minutes, value.similar_runs), ("spin_adjusted", 1, 1))
        pending = replace(make_run(1), learned_at=current.start)
        report = compare([current, pending, valid], self.rules, methods=METHODS)
        last = report["folds"][-1]
        self.assertEqual(last["training_runs"], 1)
        key = "remaining_1m"
        self.assertEqual(report["methods"]["hybrid"][key]["observations"], 3)
        self.assertEqual(report["methods"]["hybrid"]["normal_" + key]["observations"], 3)
        self.assertIn("overprediction_rate", report["methods"]["spin_adjusted"]["common_end_checkpoints"][key])
        self.assertEqual(report["spin_detection"]["proxy_labeled_runs"], 3)

    def test_zero_forecast_cannot_finish_existing_timeline(self):
        rules = replace(self.rules, prediction_method="spin_90s")
        timeline = Timeline(rules)
        run = make_run(1)
        timeline.feed(Sample(run.start - timedelta(seconds=20), 0))
        for sample in run.samples:
            timeline.feed(sample)
        now = run.samples[-1].at
        result = timeline.status(now)
        self.assertEqual(result["remaining_minutes"], 0)
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["spin"]["stage"], "stop")
        self.assertTrue(result["spin"]["applied"])
        self.assertEqual(timeline.runs, [])
