import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from washer_dashboard.backtest import compare
from washer_dashboard.model import CsvHistory, Rules, Sample, Timeline, load_settings, predict
from washer_dashboard.web import create_app
from washer_monitor.storage import JST, CsvStore


ZERO = datetime(2026, 1, 1, 23, 50, tzinfo=JST)


def at(minute):
    return ZERO + timedelta(minutes=minute)


def feed(timeline, start, currents):
    for minute, amps in enumerate(currents, start):
        timeline.feed(Sample(at(minute), amps))


def cycle(timeline, minute, duration, amps=0.8):
    feed(timeline, minute - 1, [0.0] + [amps] * duration + [0.12] * 6)


class TimelineTest(unittest.TestCase):
    def setUp(self):
        self.model = Timeline(Rules(resume_window_seconds=0))

    def test_off_ready_and_start(self):
        feed(self.model, 0, [0])
        self.assertEqual(self.model.state, "off")
        feed(self.model, 1, [0.499])
        self.assertEqual(self.model.state, "ready")
        feed(self.model, 2, [0.5])
        self.assertEqual(self.model.state, "running")
        self.assertEqual(self.model.samples[0].at, at(2))

    def test_ready_longer_than_end_window(self):
        feed(self.model, 0, [0.08] * 10)
        self.assertEqual(self.model.state, "ready")
        self.assertEqual(self.model.runs, [])
        self.assertEqual(self.model.samples, [])

    def test_short_low_current_resets_end_candidate(self):
        feed(self.model, 0, [0, 0.7, 0.12, 0, 0, 0, 0, 0.13])
        self.assertEqual(self.model.state, "running")
        self.assertEqual(self.model.samples[0].at, at(1))
        feed(self.model, 8, [0.12] * 5)
        self.assertEqual(self.model.state, "ending")
        self.assertEqual(self.model.runs, [])
        feed(self.model, 13, [0.12])
        run, = self.model.runs
        self.assertEqual(run.end, at(8))
        self.assertEqual(run.confirmed, at(13))
        self.assertEqual(run.seconds, 7 * 60)
        self.assertEqual(self.model.state, "finished")

    def test_errors_and_missing_samples_break_continuity(self):
        feed(self.model, 0, [0, 0.8, 0, 0, None])
        data = self.model.status(at(4))
        self.assertEqual(data["state"], "no_data")
        self.assertIsNone(data["current_a"])
        self.assertEqual(data["last_acquired_at"], at(3).isoformat())
        feed(self.model, 5, [0, 0])
        feed(self.model, 8, [0] * 5)
        self.assertEqual(self.model.state, "ending")
        feed(self.model, 13, [0])
        self.assertEqual(self.model.state, "finished")
        self.assertEqual(self.model.runs, [])

    def test_gap_before_start_excludes_left_truncated_run(self):
        feed(self.model, 0, [0])
        feed(self.model, 2, [0.7, 0.8] + [0] * 6)
        self.assertEqual(self.model.state, "finished")
        self.assertEqual(self.model.runs, [])

    def test_short_active_gap_recovers_forecast_without_learning(self):
        model = Timeline(Rules(resume_window_seconds=0, prediction_method="survival_median"))
        cycle(model, 1, 40)
        feed(model, 60, [0, 0.8, 0.8, 0.187])
        before = model.status(at(63))
        self.assertIsNotNone(before["remaining_minutes"])
        model.feed(Sample(at(63) + timedelta(seconds=30), None, True))
        self.assertEqual(model.status(at(63) + timedelta(seconds=30))["state"], "no_data")
        recovery = at(63) + timedelta(seconds=50)
        model.feed(Sample(recovery, 0.187))
        data = model.status(recovery)
        self.assertEqual(data["state"], "running")
        self.assertIsNotNone(data["remaining_minutes"])
        self.assertEqual(data["confidence"], "low")
        self.assertEqual(data["prediction_reason"], "short_gap_recovered")
        self.assertFalse(model.verified_run)
        for i in range(1, 8):
            model.feed(Sample(recovery + timedelta(minutes=i), 0.0))
        self.assertEqual(len(model.runs), 1)
        self.assertIsNotNone(model.status(recovery + timedelta(minutes=7))["last_completed_at"])

    def test_short_gap_with_idle_boundary_does_not_resume_forecast(self):
        model = Timeline(Rules(resume_window_seconds=0))
        cycle(model, 1, 40)
        feed(model, 60, [0, 0.8, 0.8, 0.187])
        model.feed(Sample(at(63) + timedelta(seconds=30), None, True))
        recovery = at(63) + timedelta(seconds=50)
        model.feed(Sample(recovery, 0.0))
        self.assertFalse(model.forecast_continuous)
        self.assertIsNone(model.status(recovery)["remaining_minutes"])

    def test_stale_data_suspends_estimate(self):
        cycle(self.model, 1, 20)
        feed(self.model, 30, [0, 0.8, 0.8, 0.8])
        self.assertIsNotNone(self.model.status(at(33))["remaining_minutes"])
        data = self.model.status(at(36))
        self.assertEqual(data["state"], "stale")
        self.assertIsNone(data["remaining_minutes"])
        self.assertIsNone(data["predicted_end_at"])


class PredictionTest(unittest.TestCase):
    def setUp(self):
        self.rules = Rules(resume_window_seconds=0)
        self.model = Timeline(self.rules)

    def test_similar_current_pattern_has_more_weight(self):
        cycle(self.model, 1, 20, amps=0.6)
        cycle(self.model, 40, 45, amps=2.5)
        feed(self.model, 100, [0] + [0.6] * 6)
        shorter = predict(self.model.samples, self.model.runs, self.rules)
        self.assertLess(shorter.minutes, 25)
        feed(self.model, 107, [0] * 6)
        feed(self.model, 120, [0] + [2.5] * 6)
        longer = predict(self.model.samples, self.model.runs[:2], self.rules)
        self.assertGreater(longer.minutes, 30)

    def test_gapped_training_run_reduces_confidence(self):
        for index in range(5):
            cycle(self.model, 1 + 40 * index, 20)
        feed(self.model, 200, [0, 0.8, 0.8, None] + [0.8] * 17 + [0] * 6)
        self.assertTrue(self.model.runs[-1].has_gap)
        feed(self.model, 240, [0] + [0.8] * 6)
        intact = predict(self.model.samples, self.model.runs[:5], self.rules)
        with_gap = predict(self.model.samples, self.model.runs[1:], self.rules)
        self.assertEqual(intact.confidence, "high")
        self.assertEqual(with_gap.confidence, "low")
        self.assertGreater(with_gap.upper - with_gap.lower, intact.upper - intact.lower)

    def test_small_sample_widens_range_and_empty_history_holds(self):
        cycle(self.model, 1, 15)
        feed(self.model, 30, [0, 0.8])
        self.assertEqual(self.model.status(at(31))["prediction_reason"], "collecting_initial")
        self.assertEqual(self.model.status(at(31))["prediction_method"], "duration")
        feed(self.model, 32, [0.8, 0.8])
        self.assertIsNone(predict(self.model.samples, [], self.rules))
        estimate = predict(self.model.samples, self.model.runs, self.rules)
        self.assertEqual(estimate.confidence, "low")
        self.assertGreaterEqual(estimate.upper - estimate.lower, 20)

    def test_overrun_is_not_zero(self):
        cycle(self.model, 1, 8)
        feed(self.model, 20, [0] + [0.8] * 11)
        data = self.model.status(at(31))
        self.assertEqual(data["state"], "running")
        self.assertIsNone(data["remaining_minutes"])
        self.assertEqual(data["prediction_status"], "unavailable")

    def test_walk_forward_excludes_current_and_future_runs(self):
        durations = [17, 25, 32, 43]
        for index, duration in enumerate(durations):
            cycle(self.model, 1 + 60 * index, duration)
        folds = compare(self.model.runs, self.rules, step=60, methods=("legacy",))["folds"]
        self.assertEqual([item["actual_minutes"] for item in folds], durations)
        self.assertEqual([item["training_runs"] for item in folds], [0, 1, 2, 3])
        self.assertEqual(folds[0]["methods"]["legacy"]["predictions"], 0)
        for fold in folds:
            self.assertTrue(all(at < fold["started_at"] for at in fold["training_confirmed_at"]))


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.store = CsvStore(self.directory)
        self.rules = Rules(resume_window_seconds=0)

    def record(self, start, currents):
        for minute, amps in enumerate(currents, start):
            self.store.append(at(minute), {"device_id": "washer", "result": "ok", "current_a": amps})

    def history(self):
        return CsvHistory(self.directory, "washer", self.rules)

    def test_real_csv_format_midnight_and_restart(self):
        self.record(0, [0] + [0.7] * 8 + [0] * 6)
        self.record(20, [0] + [0.9] * 14 + [0] * 3)
        self.store.append(at(38), {"device_id": "another", "result": "error"})
        original = self.history()
        current = original.refresh().status(at(37))
        self.assertEqual(current["learned_runs"], 1)
        self.assertEqual(current["history"][0]["duration_minutes"], 8)
        self.assertEqual(current["state"], "ending")
        resumed = self.history()
        self.assertEqual(resumed.refresh().status(at(37)), current)
        self.record(38, [0] * 3)
        for history in (original, resumed):
            data = history.refresh().status(at(40))
            self.assertEqual(data["state"], "finished")
            self.assertEqual(data["learned_runs"], 2)
            self.assertEqual(data["history"][0]["duration_minutes"], 14)

    def test_csv_error_and_missing_current_are_never_zero(self):
        self.record(0, [0, 0.8, 0])
        self.store.append(at(3), {"device_id": "washer", "result": "error", "current_a": 0})
        self.record(4, [None])
        model = self.history().refresh()
        self.assertEqual(model.status(at(4))["current_series"][-2:], [
            [at(3).isoformat(), None], [at(4).isoformat(), None],
        ])
        self.assertEqual(model.state, "no_data")

    def test_dashboard_and_api_are_read_only_update_and_protect_credentials(self):
        self.record(0, [0] + [0.7] * 15 + [0] * 6)
        self.record(30, [0] + [0.8] * 4)
        elapsed = [0]
        now = [at(34)]
        app = create_app(self.history(), now=lambda: now[0], clock=lambda: elapsed[0])
        with patch.dict(os.environ, {"SWITCHBOT_TOKEN": "hidden-token", "SWITCHBOT_SECRET": "hidden-secret"}):
            client = app.test_client()
            response = client.get("/api/status")
            data = response.get_json()
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(data["state"], "running")
            self.assertIsInstance(data["remaining_minutes"], int)
            self.assertEqual(len(data["remaining_range_minutes"]), 2)
            self.assertIsNotNone(data["predicted_end_at"])
            page = client.get("/").get_data(as_text=True)
            self.assertIn("終了までの予測残り時間", page)
            self.assertIn('http-equiv="refresh" content="20"', page)
            self.assertIn('id="current-chart"', page)
            self.assertNotIn("hidden-token", page + json.dumps(data))
            self.assertNotIn("hidden-secret", page + json.dumps(data))
            self.assertEqual(client.post("/api/status").status_code, 405)
            self.record(35, [0])
            now[0] = at(35)
            self.assertEqual(client.get("/api/status").json["state"], "running")
            elapsed[0] = 20
            self.assertEqual(client.get("/api/status").json["state"], "ending")
            now[0] = at(38)
            self.assertIsNone(client.get("/api/status").json["remaining_minutes"])
            self.assertEqual(client.get("/api/status").json["state"], "stale")

    def test_completion_display_survives_idle_and_restart(self):
        self.record(0, [0] + [0.8] * 10 + [0] * 12)
        now = [at(22)]
        clock = [0]
        def restart():
            return create_app(self.history(), now=lambda: now[0],
                              clock=lambda: clock[0]).test_client()
        client = restart()
        for current in (client, restart()):
            data = current.get("/api/status").get_json()
            self.assertEqual(data["state"], "off")
            self.assertEqual(data["last_completed_at"], at(11).isoformat())
            self.assertEqual(data["last_completed_duration_minutes"], 10.0)
            page = current.get("/").get_data(as_text=True)
            self.assertIn("前回の洗濯結果", page)
            self.assertIn("洗濯終了", page)
            self.assertIn(at(11).isoformat()[:16].replace("T", " "), page)
            self.assertNotIn("終了までの予測残り時間", page)
        self.record(23, [0.08])
        now[0] = at(23)
        clock[0] += 60
        self.assertEqual(client.get("/api/status").json["state"], "ready")
        self.assertIn("前回の洗濯結果", client.get("/").get_data(as_text=True))
        self.record(24, [0.8])
        now[0] = at(24)
        clock[0] += 60
        self.assertEqual(client.get("/api/status").json["state"], "running")
        page = client.get("/").get_data(as_text=True)
        self.assertIn("終了までの予測残り時間", page)
        self.assertNotIn("前回の洗濯結果", page)
        now[0] = at(28)
        self.assertEqual(client.get("/api/status").json["state"], "stale")
        page = client.get("/").get_data(as_text=True)
        self.assertIn("データ更新待ち", page)
        self.assertNotIn("前回の洗濯結果", page)

    def test_completion_after_unbridgeable_gap_is_visible_but_not_learned(self):
        self.rules = Rules(resume_window_seconds=120)
        self.record(0, [0] + [0.8] * 10 + [0] * 12)
        self.record(30, [0, 0.8, 0.8, 0.187])
        self.store.append(at(34), {"device_id": "washer", "result": "error"})
        self.record(35, [0.187, 0.8, 0.8] + [0] * 10)
        for _ in range(2):
            client = create_app(self.history(), now=lambda: at(47)).test_client()
            data = client.get("/api/status").get_json()
            self.assertEqual(data["state"], "off")
            self.assertEqual(data["learned_runs"], 1)
            self.assertEqual(data["last_completed_at"], at(38).isoformat())
            self.assertFalse(data["last_completed_verified"])
            self.assertEqual(data["last_completed_duration_minutes"], 7.0)
            page = client.get("/").get_data(as_text=True)
            self.assertIn("前回の洗濯結果", page)
            self.assertIn("欠測等のため学習対象外", page)
            self.assertIn(at(38).isoformat()[:16].replace("T", " "), page)
            self.assertNotIn("終了までの予測残り時間", page)

    def test_idle_without_history_does_not_claim_completion(self):
        self.record(0, [0, 0])
        client = create_app(self.history(), now=lambda: at(1)).test_client()
        self.assertIsNone(client.get("/api/status").json["last_completed_at"])
        page = client.get("/").get_data(as_text=True)
        self.assertIn("終了記録はまだありません。", page)
        self.assertNotIn("前回の洗濯結果", page)

    def test_api_recovers_and_learns_across_restarts(self):
        for start in (0, 40, 80):
            self.record(start, [0] + [0.8] * 20 + [0] * 6)
        self.record(120, [0] + [0.8] * 6)
        now = [at(126)]
        clock = [0]

        def restart():
            return create_app(self.history(), now=lambda: now[0], clock=lambda: clock[0]).test_client()

        def read(minute, client):
            now[0] = at(minute)
            clock[0] += 60
            return client.get("/api/status").get_json()

        client = restart()
        self.assertEqual(read(126, client)["confidence"], "medium")
        self.store.append(at(127), {"device_id": "washer", "result": "error", "current_a": 0})
        failed = read(127, client)
        self.assertEqual(failed["state"], "no_data")
        self.assertIsNone(failed["remaining_minutes"])
        self.assertIsNone(failed["current_a"])
        self.assertEqual(failed["last_acquired_at"], at(126).isoformat())
        self.assertEqual(restart().get("/api/status").json, failed)

        self.record(128, [0.8])
        recovered = read(128, client)
        self.assertEqual(recovered["started_at"], at(121).isoformat())
        self.assertEqual(recovered["state"], "running")
        self.assertEqual(recovered["confidence"], "low")
        self.assertGreater(recovered["remaining_minutes"], 0)
        self.assertEqual(restart().get("/api/status").json, recovered)

        # An absent row and an explicit empty value are separate interruptions.
        self.record(130, [0.8, None, 0.8, 0.8])
        self.assertGreater(read(133, client)["remaining_minutes"], 0)
        self.record(134, [0] * 5)
        self.assertEqual(read(138, client)["state"], "ending")
        self.assertEqual(restart().get("/api/status").json["learned_runs"], 3)
        self.record(139, [0])
        self.assertEqual(read(139, client)["state"], "finished")
        model = self.history().refresh()
        self.assertEqual(len(model.runs), 4)
        self.assertEqual(model.runs[-1].end, at(134))
        self.assertTrue(model.runs[-1].has_gap)
        self.assertEqual(restart().get("/api/status").json["learned_runs"], 4)

    def test_ambiguous_gaps_do_not_create_history(self):
        cases = {
            "long gap with high current at both ends": (7, 0.8, 0.8),
            "short gap begins with low current": (5, 0.1, 0.8),
            "short gap ends with low current": (5, 0.8, 0.1),
        }
        for case, (recovered_at, before, after) in cases.items():
            with self.subTest(case=case):
                model = Timeline(self.rules)
                cycle(model, -30, 15)
                feed(model, 0, [0, 0.8, 0.8, before, None])
                feed(model, recovered_at, [after])
                status = model.status(at(recovered_at))
                self.assertIsNone(status["remaining_minutes"])
                if after > self.rules.end_a:
                    feed(model, recovered_at + 1, [0] * 5)
                    self.assertEqual(model.state, "ending")
                    feed(model, recovered_at + 6, [0])
                else:
                    feed(model, recovered_at + 1, [0] * 4)
                    self.assertEqual(model.state, "ending")
                    feed(model, recovered_at + 5, [0])
                self.assertEqual(model.state, "finished")
                self.assertEqual(len(model.runs), 1)

    def test_gap_at_least_as_long_as_end_window_is_never_bridged(self):
        rules = Rules(end_seconds=120)
        model = Timeline(rules)
        feed(model, 0, [0, 0.8, None, 0.8] + [0] * 3)
        self.assertEqual(model.state, "finished")
        self.assertEqual(model.runs, [])

    def test_legacy_config_and_dashboard_overrides(self):
        config = self.directory / "config.ini"
        config.write_text("[monitor]\ndevice_id = washer\ninterval_seconds = 60\n")
        self.assertEqual(load_settings(config), ("washer", Rules(), "0.0.0.0", 8080))
        with config.open("a") as stream:
            stream.write("\n[dashboard]\nport = 8088\nstart_a = 0.6\nend_seconds = 240\nbridge_gap_seconds = 0\n")
        self.assertEqual(load_settings(config), ("washer", Rules(start_a=0.6, end_seconds=240, bridge_gap_seconds=0),
                                                 "0.0.0.0", 8088))
