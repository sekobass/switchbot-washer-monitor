import codecs
import csv
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

from washer_monitor.__main__ import monitor_lock
from washer_monitor.api import ApiError, SwitchBot, auth_headers
from washer_monitor.budget import Budget
from washer_monitor.monitor import run
from washer_monitor.storage import CsvStore, read_measurements

JP = {
    "deviceId": "ABC123", "deviceType": "Plug Mini (JP)", "voltage": 101,
    "electricCurrent": 1200, "weight": 8.2, "electricityOfDay": 42,
}


def envelope(body):
    return io.BytesIO(json.dumps({"statusCode": 100, "body": body}).encode())


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


class FakeStop:
    def __init__(self, end):
        self.elapsed = 0
        self.end = end

    def is_set(self):
        return self.elapsed >= self.end

    def wait(self, duration):
        self.elapsed += duration
        return self.is_set()


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "api.sqlite3"
        self.start = datetime(2026, 1, 1, 14, 58, tzinfo=timezone.utc)

    def client(self, responses, budget=None):
        requests = Mock(side_effect=responses)
        return SwitchBot("token", "secret", budget or Budget(self.db),
                         open_request=requests), requests

    def test_signature(self):
        self.assertEqual(auth_headers("dummy-token", "dummy-secret", 1700000000000, "abc123"), {
            "Authorization": "dummy-token", "t": "1700000000000", "nonce": "abc123",
            "sign": "tJ3/BSJDLzbzwZeASUhICLOhms4eu9UoHQR1p0rNJSo=",
        })

    def test_list_devices(self):
        physical = {"deviceId": "ABC123", "deviceName": "洗濯機", "deviceType": "Plug Mini (JP)"}
        remote = {"deviceId": "remote", "deviceName": "照明", "remoteType": "Light"}
        client, requests = self.client([
            envelope({"deviceList": [physical], "infraredRemoteList": [remote]}),
        ])
        self.assertEqual(client.devices(), [physical, remote])
        request = requests.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.switch-bot.com/v1.1/devices")
        self.assertEqual(request.method, "GET")

    def test_fetch_jp_measurements(self):
        client, requests = self.client([envelope(JP)])
        row = read_measurements(client.status("ABC123"))
        self.assertEqual(requests.call_args.args[0].full_url,
                         "https://api.switch-bot.com/v1.1/devices/ABC123/status")
        self.assertEqual(row["current_a"], 1.2)
        self.assertEqual(row["voltage_v"], 101)
        self.assertEqual(row["weight_api_raw"], 8.2)
        self.assertEqual(row["daily_usage_minutes"], 42)
        self.assertIsNone(row["instant_power_w"])
        self.assertIsNone(row["power_state"])

    def test_model_specific_power(self):
        for region in ("EU", "IT"):
            row = read_measurements({
                "deviceType": f"Plug Mini ({region})", "switchStatus": 0,
                "power": 33.2, "usedElectricity": 340,
            })
            self.assertEqual(row["instant_power_w"], 33.2)
            self.assertEqual(row["daily_energy_watt_minutes"], 340)
            self.assertEqual(row["power_state"], "OFF")
        self.assertEqual(read_measurements({"deviceType": "Plug", "power": "on"})["power_state"], "ON")

    def test_missing_and_actual_zero(self):
        store = CsvStore(self.root)
        store.append(self.start, read_measurements({"electricCurrent": 0, "voltage": None}))
        row, = read_csv(self.root / "washer_2026-01-01.csv")
        self.assertEqual(row["current_a"], "0.0")
        for key in ("voltage_v", "instant_power_w", "weight_api_raw", "power_state"):
            self.assertEqual(row[key], "")

    def test_append_restart_and_jst_rollover(self):
        CsvStore(self.root).append(self.start, {"result": "ok"})
        CsvStore(self.root).append(self.start + timedelta(seconds=60), {"result": "error"})
        CsvStore(self.root).append(self.start + timedelta(seconds=120), {"result": "ok"})
        first = self.root / "washer_2026-01-01.csv"
        rows = read_csv(first)
        self.assertEqual([row["result"] for row in rows], ["ok", "error"])
        self.assertEqual(rows[0]["timestamp_jst"], "2026-01-01T23:58:00+09:00")
        self.assertTrue(first.read_bytes().startswith(codecs.BOM_UTF8))
        self.assertEqual(first.read_bytes().count(codecs.BOM_UTF8), 1)
        self.assertEqual(first.read_text().count("timestamp_jst"), 1)
        self.assertEqual(read_csv(self.root / "washer_2026-01-02.csv")[0]["timestamp_jst"],
                         "2026-01-02T00:00:00+09:00")

    def monitor(self, responses, end):
        stop = FakeStop(end)
        client, requests = self.client(responses)
        run(client, CsvStore(self.root), "ABC123", 60, stop, clock=lambda: stop.elapsed,
            now=lambda: self.start + timedelta(seconds=stop.elapsed))
        return requests

    def test_60_second_schedule(self):
        requests = self.monitor([envelope(JP) for _ in range(3)], 180)
        self.assertEqual(requests.call_count, 3)
        rows = read_csv(self.root / "washer_2026-01-01.csv")
        self.assertEqual([row["timestamp_jst"][11:19] for row in rows], ["23:58:00", "23:59:00"])
        self.assertEqual(len(read_csv(self.root / "washer_2026-01-02.csv")), 1)

    def test_full_day_at_default_interval(self):
        requests = self.monitor([envelope(JP) for _ in range(1440)], 86400)
        self.assertEqual(requests.call_count, 1440)
        rows = read_csv(self.root / "washer_2026-01-01.csv")
        rows += read_csv(self.root / "washer_2026-01-02.csv")
        self.assertEqual(len(rows), 1440)
        stamps = [datetime.fromisoformat(row["timestamp_jst"]) for row in rows]
        self.assertTrue(all(b - a == timedelta(minutes=1) for a, b in zip(stamps, stamps[1:])))

    def test_outage_backoff_and_recovery(self):
        with self.assertLogs("washer_monitor.monitor", level="INFO") as logs:
            requests = self.monitor([
                URLError("private detail"), TimeoutError("private detail"), envelope(JP),
            ], 120)
        self.assertEqual(requests.call_count, 3)
        rows = read_csv(self.root / "washer_2026-01-01.csv")
        self.assertEqual([row["timestamp_jst"][11:19] for row in rows],
                         ["23:58:00", "23:58:10", "23:59:00"])
        self.assertEqual([row["result"] for row in rows], ["error", "error", "ok"])
        self.assertEqual(rows[0]["error_code"], "communication_error")
        self.assertEqual(rows[0]["current_a"], "")
        self.assertIn("復旧", logs.output[-1])
        self.assertNotIn("private detail", "\n".join(logs.output))

    def test_persistent_rolling_limit(self):
        now = [100_000]
        client, requests = self.client([envelope(JP), envelope(JP)],
                                       Budget(self.db, limit=1, clock=lambda: now[0]))
        client.status("ABC123")
        client.budget = Budget(self.db, limit=1, clock=lambda: now[0])
        with self.assertRaisesRegex(ApiError, "local_api_limit"):
            client.status("ABC123")
        self.assertEqual(requests.call_count, 1)
        now[0] += 86400
        client.status("ABC123")
        self.assertEqual(requests.call_count, 2)

    def test_server_rate_limit_persists_and_expires(self):
        for status in (401, 429):
            with self.subTest(status=status):
                db = self.root / f"{status}.sqlite3"
                now = [100_000]
                headers = Message()
                headers["Retry-After"] = "7200"
                error = HTTPError("https://api.switch-bot.com", status, "Unauthorized",
                                  headers, io.BytesIO())
                client, requests = self.client([error, envelope(JP)],
                                               Budget(db, clock=lambda: now[0]))
                with self.assertRaisesRegex(ApiError, f"http_{status}"):
                    client.status("ABC123")
                client.budget = Budget(db, clock=lambda: now[0])
                now[0] += 7199
                with self.assertRaisesRegex(ApiError, "api_cooldown"):
                    client.status("ABC123")
                self.assertEqual(requests.call_count, 1)
                now[0] += 1
                client.status("ABC123")
                self.assertEqual(requests.call_count, 2)

    def test_monitor_lock(self):
        path = self.root / "monitor.lock"
        with monitor_lock(path):
            with self.assertRaises(ValueError), monitor_lock(path):
                self.fail("second lock was acquired")
        with monitor_lock(path):
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
