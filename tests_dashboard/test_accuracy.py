import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from washer_dashboard.backtest import compare
from washer_dashboard.journal import PredictionJournal
from washer_dashboard.model import CsvHistory, Rules, Run, Sample, Timeline
from washer_dashboard.prediction import estimate, exclusion, waveform
from washer_dashboard.web import create_app
from washer_monitor.storage import JST, CsvStore

ZERO = datetime(2026, 12, 1, tzinfo=JST)


def synthetic_run(index, minutes, *, step=20, long=False):
    start = ZERO + timedelta(hours=3 * index)
    seconds = minutes * 60
    samples = tuple(
        Sample(start + timedelta(seconds=t), (1.4 if long else 0.7)
               + (0.5 if (t // 180) % 2 == 0 else 0))
        for t in range(0, seconds, step)
    )
    end = start + timedelta(seconds=seconds)
    return Run(start, end, end + timedelta(minutes=5), samples, False)


def training_set():
    specs = ((39, False, 60), (43, False, 20), (2, False, 20), (75, True, 60),
             (40, False, 20), (78, True, 20), (45, False, 60), (81, True, 20),
             (42, False, 20))
    return [synthetic_run(i, minutes, step=step, long=long)
            for i, (minutes, long, step) in enumerate(specs)]


class AccuracyTest(unittest.TestCase):
    def setUp(self):
        self.rules = Rules()

    def test_short_run_retained_but_excluded_and_threshold_configurable(self):
        timeline = Timeline(self.rules)
        for minute, amps in enumerate([0, 0.8, 0.8] + [0] * 8):
            timeline.feed(Sample(ZERO + timedelta(minutes=minute), amps))
            if minute == 8:
                self.assertEqual(timeline.state, "finished")
                self.assertEqual(timeline.runs, [])
        self.assertEqual(timeline.state, "off")
        run, = timeline.runs
        self.assertEqual(exclusion(run, self.rules), "below_minimum_duration")
        self.assertIsNone(exclusion(run, replace(self.rules, min_training_seconds=120)))
        status = timeline.status(timeline.last.at)
        self.assertEqual((status["total_runs"], status["learned_runs"], status["excluded_runs"]), (1, 0, 1))
        self.assertEqual(status["history"][0]["exclusion_reason"], "below_minimum_duration")

    def test_mixed_cadence_has_same_profile_at_aligned_transitions(self):
        fast = synthetic_run(0, 42)
        slow = synthetic_run(0, 42, step=60)
        self.assertEqual(waveform(fast.samples, 600, self.rules),
                         waveform(slow.samples, 600, self.rules))

    def test_waveform_uses_prefix_and_skips_errors_and_unobserved_gaps(self):
        run = synthetic_run(0, 42, step=60)
        sample = run.samples
        prefix = sample[:2] + (replace(sample[2], amps=None),) + sample[5:8]
        features = waveform(prefix, 480, self.rules)
        self.assertIsNotNone(features[0])
        self.assertEqual(features[1:5], (None, None, None, None))
        self.assertIsNone(features[-1])
        self.assertEqual(waveform(sample, 420, self.rules), waveform(sample[:8], 420, self.rules))

    def test_small_history_and_overrun(self):
        past = synthetic_run(0, 35)
        current = synthetic_run(1, 50).samples
        self.assertIsNone(estimate(current[:10], [], self.rules))
        result = estimate(current[:10], [past], self.rules)
        self.assertEqual((result.confidence, result.method), ("low", "pi_waveform"))
        self.assertIsNone(estimate(current, [past], self.rules))

    def test_short_history_is_excluded_from_standard_estimate(self):
        current = synthetic_run(2, 42).samples[:8]
        runs = [synthetic_run(0, 4), synthetic_run(1, 42)]
        self.assertEqual(estimate(current, runs, self.rules).minutes,
                         estimate(current, runs[1:], self.rules).minutes)
        self.assertIsNone(estimate(current, runs[:1], self.rules))

    def test_pattern_inference_uses_observed_wave_and_enough_examples(self):
        runs = training_set()[:7]
        long = synthetic_run(9, 80, long=True).samples[:61]
        normal = synthetic_run(9, 43).samples[:61]
        long_result = estimate(long, runs, self.rules)
        normal_result = estimate(normal, runs, self.rules)
        self.assertEqual(long_result.pattern, "long")
        self.assertEqual(normal_result.pattern, "normal")
        self.assertGreater(long_result.minutes, normal_result.minutes + 10)
        self.assertIsNone(estimate(long, runs[:4], self.rules).pattern)

    def test_backtest_does_not_train_on_late_confirmation_or_future(self):
        previous, target, future = [synthetic_run(i, 40) for i in range(3)]
        previous = replace(previous, confirmed=target.start)
        report = compare([future, target, previous], self.rules, step=60)
        self.assertEqual([fold["training_runs"] for fold in report["folds"]], [0, 0, 2])
        self.assertEqual(report["methods"]["hybrid"]["at_10m"]["observations"], 3)
        for scores in report["methods"].values():
            self.assertLessEqual(scores["common_predictions"]["predictions"], scores["overall"]["predictions"])

    def test_live_restart_deduplicates_and_links_actual_finish(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "data"
            store = CsvStore(source)
            device = "washer"
            journal_path = root / "state" / "predictions.sqlite3"
            first = synthetic_run(0, 12, step=60)
            second = synthetic_run(1, 14, step=60)

            def save(at, amps):
                store.append(at, {"device_id": device, "current_a": amps, "result": "ok"})

            def save_run(run, samples):
                save(run.start - timedelta(minutes=1), 0)
                for item in samples:
                    save(item.at, item.amps)

            def end(run):
                for minute in range(8):
                    save(run.end + timedelta(minutes=minute), 0)

            def read(now):
                app = create_app(CsvHistory(source, device, self.rules),
                                 journal=PredictionJournal(journal_path, device), now=lambda: now)
                with app.test_client() as client:
                    page = client.get("/")
                    self.assertIn("予測・学習の詳細", page.get_data(as_text=True))
                    return client.get("/api/status").get_json()

            save_run(first, first.samples)
            end(first)
            save_run(second, second.samples[:7])
            before = {p: p.read_bytes() for p in source.glob("*.csv")}
            now = second.samples[6].at
            self.assertEqual(read(now)["learned_runs"], 1)
            self.assertEqual(read(now + timedelta(seconds=20))["learned_runs"], 1)
            self.assertEqual({p: p.read_bytes() for p in before}, before)
            save_run_tail = second.samples[7:]
            for item in save_run_tail:
                save(item.at, item.amps)
            end(second)
            self.assertEqual(read(second.confirmed + timedelta(minutes=2))["learned_runs"], 2)
            with sqlite3.connect(journal_path) as db:
                rows = db.execute("SELECT run_id, actual_end_at, error_minutes FROM predictions").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][:2], (second.start.isoformat(), second.end.isoformat()))
            self.assertEqual(rows[0][2], -2)
