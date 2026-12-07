import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from washer_dashboard import model
from washer_dashboard.backtest import compare
from washer_dashboard.pi_baseline import profile, predict
from washer_dashboard.prediction import contains_gap, estimate, waveform
from washer_dashboard.web import create_app
from washer_monitor.storage import JST, CsvStore

BASE = datetime(2026, 1, 1, 23, 50, tzinfo=JST)


def at(seconds):
    return BASE + timedelta(seconds=seconds)


def amps_at(seconds):
    return (0.8, 1.4, 0.6, 1.8)[seconds // 60 % 4]


class MixedCadenceTests(unittest.TestCase):
    def test_profiles_and_forecasts_use_the_same_time_axis(self):
        rules = model.Rules()
        profiles = []
        data = []
        for cadence in (range(0, 421, 60), range(0, 421, 20),
                        [0, 60, 120, 180, *range(200, 421, 20)]):
            samples = tuple(model.Sample(at(s), amps_at(s)) for s in cadence)
            profiles.append(profile(samples, rules, 420))
            data.append(samples)
        self.assertEqual(profiles[0], profiles[1])
        self.assertEqual(profiles[0], profiles[2])
        past = model.Run(at(-5000), at(-3800), at(-3500), data[0], False, at(-3380))
        estimates = [predict(samples, [past], rules) for samples in data]
        self.assertIsNotNone(estimates[0])
        self.assertEqual(estimates[0], estimates[1])
        self.assertEqual(estimates[0], estimates[2])
        improved = [estimate(samples, [past], rules) for samples in data]
        self.assertIsNotNone(improved[0])
        self.assertEqual(improved, [improved[0]] * 3)

    def test_backtest_excludes_history_still_in_confirmation_window(self):
        rules = model.Rules()
        samples = tuple(model.Sample(at(s), 0.8) for s in range(0, 121, 20))
        closing = model.Run(at(-900), at(-390), at(-90), samples, False, at(30))
        target = model.Run(at(0), at(300), at(600), samples, False, at(720))
        already_known = model.Run(at(-2000), at(-1700), at(-1400), samples, False, at(-1280))
        result = compare([target, closing, already_known], rules, methods=("pi_baseline", "hybrid"))
        self.assertEqual([fold["training_runs"] for fold in result["folds"]], [0, 1, 1])

    def test_missing_intervals_are_excluded_from_time_weighting(self):
        rules = model.Rules()
        baseline = tuple(model.Sample(at(s), 0.8) for s in range(0, 601, 20))
        explicit = tuple(model.Sample(item.at, None) if item.at == at(200) else item
                         for item in baseline)
        implicit = tuple(item for item in baseline if item.at != at(200))
        complete, full_coverage = profile(baseline, rules, 600)
        self.assertEqual(full_coverage, 1)
        for samples in (explicit, implicit):
            features, coverage = profile(samples, rules, 600)
            self.assertLess(coverage, 1)
            self.assertAlmostEqual(features[0], complete[0])
            self.assertAlmostEqual(features[2], 1)
            self.assertTrue(contains_gap(samples, rules))
            self.assertIsNone(waveform(samples, 600, rules)[3])

    def test_reconstructs_runs_in_legacy_and_mixed_csv_without_writing_them(self):
        for cadence in ((60, 60), (20, 20), (60, 20)):
            with self.subTest(cadence=cadence), tempfile.TemporaryDirectory() as tmp:
                store = CsvStore(Path(tmp))
                for start, step in zip((0, 1800), cadence):
                    for seconds in range(-step, 601, step):
                        amps = amps_at(seconds) if 0 <= seconds < 600 else 0
                        store.append(at(start + seconds),
                                     {"device_id": "washer", "result": "ok", "current_a": amps})
                    for seconds in range(600 + step, 1021, step):
                        store.append(at(start + seconds),
                                     {"device_id": "washer", "result": "ok", "current_a": 0})
                before = {path: path.read_bytes() for path in Path(tmp).glob("*.csv")}
                runs = model.CsvHistory(Path(tmp), "washer", model.Rules()).refresh().runs
                result = compare(runs, model.Rules(), methods=("pi_baseline", "hybrid"))
                self.assertEqual([run.seconds for run in runs], [600, 600])
                self.assertEqual([fold["training_runs"] for fold in result["folds"]], [0, 1])
                self.assertGreater(result["folds"][1]["methods"]["pi_baseline"]["variants"]["waveform"], 0)
                self.assertEqual({path: path.read_bytes() for path in before}, before)


class DashboardReasonsAndResumeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.store = CsvStore(self.directory)
        self.rules = model.Rules()
        self.when = 0
        self.clock = 0

    def client(self):
        history = model.CsvHistory(self.directory, "washer", self.rules)
        return create_app(history, now=lambda: at(self.when),
                          clock=lambda: self.clock).test_client()

    def record(self, seconds, amps, result="ok", **other):
        self.store.append(at(seconds), {"device_id": "washer", "result": result,
                                        "current_a": amps, **other})
        self.when = seconds
        self.clock += 20

    def assert_reason(self, client, code, message):
        self.assertEqual(client.get("/api/status").json["prediction_reason"], code)
        self.assertIn(message, client.get("/").get_data(as_text=True))

    def test_reasons_and_display(self):
        client = self.client()
        self.assert_reason(client, "latest_unavailable", "最新の測定データを取得できていません")
        self.record(20, 0.8)
        self.assert_reason(client, "unverified_start", "洗濯が始まる前後の電流データ")
        for sec in range(40, 481, 20):
            self.record(sec, 0)
        self.record(500, 0.8)
        self.assert_reason(client, "collecting_initial", "開始から2分間")
        for sec in range(520, 621, 20):
            self.record(sec, 0.8)
        self.assert_reason(client, "no_history", "まだ終了まで記録できた洗濯がありません")
        self.record(640, None)
        self.assert_reason(client, "missing_current", "電流データが途切れ")
        self.record(660, None, result="error")
        self.assert_reason(client, "latest_unavailable", "最新の測定データを取得できていません")

    def test_approximation_and_exhausted_history(self):
        self.record(-20, 0)
        for sec in range(0, 901, 20):
            self.record(sec, 0.8 if sec < 480 else 0)
        client = self.client()
        self.record(920, 0.8)
        early = client.get("/api/status").json
        self.assertEqual(early["prediction_method"], "duration")
        self.assertGreater(early["remaining_minutes"], 0)
        self.assertIn("過去の運転時間からの目安", client.get("/").get_data(as_text=True))
        for sec in range(940, 1041, 20):
            self.record(sec, 0.8)
        self.assertEqual(client.get("/api/status").json["prediction_variant"], "pi_waveform")
        for sec in range(1060, 1221, 20):
            self.record(sec, 0.8)
        self.assertEqual(client.get("/api/status").json["prediction_method"], "waveform")
        self.assertIn("電流の推移から予測", client.get("/").get_data(as_text=True))
        for sec in range(1240, 1401, 20):
            self.record(sec, 0.8)
        self.assert_reason(client, "no_comparable_history", "今の運転と比べられる過去")
        self.assertIsNone(client.get("/api/status").json["remaining_minutes"])

    def test_pause_after_confirmation_rejoins_across_restart(self):
        self.record(-20, 0)
        for sec in range(0, 421, 20):
            self.record(sec, 0.8 if sec < 120 else 0)
        client = self.client()
        status = client.get("/api/status").json
        self.assertEqual(status["state"], "finished")
        self.assertEqual(status["learned_runs"], 0)

        for sec in range(440, 521, 20):
            self.record(sec, 0 if sec < 480 else 0.8)
        live = client.get("/api/status").json
        self.assertEqual(live["state"], "running")
        self.assertEqual(live["started_at"], at(0).isoformat())
        self.assertEqual(self.client().get("/api/status").json, live)

        for sec in range(540, 961, 20):
            self.record(sec, 0)
        reconstructed = model.CsvHistory(self.directory, "washer", self.rules).refresh()
        run, = reconstructed.runs
        self.assertEqual(run.start, at(0))
        self.assertEqual(run.end, at(540))
        self.assertEqual(run.confirmed, at(840))
        self.assertEqual(run.learned_at, at(960))
        self.assertEqual(client.get("/api/status").json["learned_runs"], 1)
        prediction_times = []
        def record_evaluation(samples, runs, rules, **kwargs):
            prediction_times.append(kwargs["elapsed"])
            return None
        with patch("washer_dashboard.backtest.estimate", side_effect=record_evaluation):
            compare([run], self.rules, methods=("pi_baseline",))
        self.assertIn(400, prediction_times)
        self.assertNotIn(420, prediction_times)
        self.assertNotIn(460, prediction_times)
        self.assertIn(480, prediction_times)

    def test_gap_during_resume_window_does_not_create_a_false_history(self):
        self.record(-20, 0)
        for sec in range(0, 421, 20):
            self.record(sec, 0.8 if sec < 120 else 0)
        self.record(440, None)
        self.record(460, 0.8)
        for sec in range(480, 921, 20):
            self.record(sec, 0)
        self.assertEqual(self.client().get("/api/status").json["learned_runs"], 0)

    def test_append_reads_only_new_complete_records(self):
        self.record(0, 0)
        history = model.CsvHistory(self.directory, "washer", self.rules)
        original = history.refresh()
        self.record(20, 0.8, device_type="Plug,\nMini")
        csv_path, = self.directory.glob("*.csv")
        with patch.object(model, "csv_samples", wraps=model.csv_samples) as read:
            self.assertIs(history.refresh(), original)
            self.assertEqual(history.timeline.last.at, at(20))
            parsed_text = read.call_args.args[0].getvalue()
            self.assertNotIn(at(0).isoformat(), parsed_text)
            self.assertIn(at(20).isoformat(), parsed_text)
            history.refresh()
            self.assertEqual(read.call_count, 1)
        with csv_path.open("ab") as stream:
            stream.write(f'{at(40).isoformat()},washer,"unfinished\n'.encode())
        history.refresh()
        self.assertEqual(history.timeline.last.at, at(20))
        fresh = model.CsvHistory(self.directory, "washer", self.rules)
        self.assertEqual(fresh.refresh().last.at, at(20))
        with csv_path.open("ab") as stream:
            stream.write(b'record",ok,,,,0.5,,,,\r\n')
        self.assertEqual(history.refresh().last.at, at(40))
