"""JSTの日付で分割した CSV への追記。"""

import codecs
import csv
import math
from datetime import timedelta, timezone

JST = timezone(timedelta(hours=9), "JST")
MEASUREMENTS = (
    "power_state", "voltage_v", "current_a", "instant_power_w",
    "weight_api_raw", "daily_usage_minutes", "daily_energy_watt_minutes",
)
FIELDS = ("timestamp_jst", "device_id", "device_type", "result", "error_code", *MEASUREMENTS)


def number(value):
    if isinstance(value, float) and math.isfinite(value):
        return value
    return value if type(value) is int else None


def read_measurements(body):
    device_type = body.get("deviceType")
    power = body.get("power")
    state = body.get("powerState")
    if not isinstance(state, str) or state.lower() not in ("on", "off"):
        state = power if isinstance(power, str) else ""
        switch = body.get("switchStatus")
        if type(switch) is int and switch in (0, 1):
            state = "on" if switch else "off"
    current = number(body.get("electricCurrent"))
    return {
        "device_type": device_type if isinstance(device_type, str) else None,
        "power_state": state.upper() if state.lower() in ("on", "off") else None,
        "voltage_v": number(body.get("voltage")),
        "current_a": current / 1000 if current is not None else None,
        "instant_power_w": number(power) if device_type in ("Plug Mini (EU)", "Plug Mini (IT)") else None,
        "weight_api_raw": number(body.get("weight")),
        "daily_usage_minutes": number(body.get("electricityOfDay")),
        "daily_energy_watt_minutes": number(body.get("usedElectricity")),
    }


class CsvStore:
    def __init__(self, directory):
        self.directory = directory

    def append(self, when, row):
        when = when.astimezone(JST)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"washer_{when.date().isoformat()}.csv"
        with path.open("a+", encoding="utf-8", newline="") as stream:
            stream.seek(0)
            first_line = stream.readline()
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            if not first_line:
                stream.write(codecs.BOM_UTF8.decode("utf-8"))
                writer.writeheader()
            elif first_line.rstrip("\r\n") != "\ufeff" + ",".join(FIELDS):
                raise OSError("CSV header mismatch")
            writer.writerow({**row, "timestamp_jst": when.isoformat(timespec="seconds")})
