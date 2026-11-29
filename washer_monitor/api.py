"""SwitchBot Cloud API v1.1 の読み取りクライアント。"""

import base64
import hashlib
import hmac
import http.client
import json
import time
import uuid
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE_URL = "https://api.switch-bot.com/v1.1"


class ApiError(Exception):
    def __init__(self, code, *, transient=False, cooldown=0):
        super().__init__(code)
        self.code = code
        self.transient = transient
        self.cooldown = cooldown


def auth_headers(token, secret, timestamp_ms, nonce):
    message = f"{token}{timestamp_ms}{nonce}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).digest()
    return {
        "Authorization": token,
        "sign": base64.b64encode(digest).decode("ascii"),
        "t": str(timestamp_ms),
        "nonce": nonce,
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_after(value):
    if value:
        try:
            return max(0, int(value))
        except ValueError:
            try:
                return max(0, parsedate_to_datetime(value).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError, OSError):
                pass
    return 0


class SwitchBot:
    def __init__(self, token, secret, budget, *, open_request=None):
        self.token = token
        self.secret = secret
        self.budget = budget
        self.open_request = open_request or build_opener(NoRedirect()).open

    def _get(self, path):
        request = Request(
            BASE_URL + path,
            headers=auth_headers(self.token, self.secret, time.time_ns() // 1_000_000,
                                 str(uuid.uuid4())),
            method="GET",
        )
        self.budget.reserve()
        try:
            with self.open_request(request, timeout=10) as response:
                result = json.load(response)
        except HTTPError as error:
            with error:
                delay = retry_after(error.headers.get("Retry-After") if error.headers else None)
                if error.code in (401, 429):
                    self._suspend(f"http_{error.code}", max(3600, delay))
                if error.code == 503 and delay:
                    self._suspend("http_503", delay)
                raise ApiError(f"http_{error.code}", transient=500 <= error.code < 600) from None
        except (OSError, http.client.HTTPException):
            raise ApiError("communication_error", transient=True) from None
        except (ValueError, RecursionError):
            raise ApiError("invalid_json", transient=True) from None

        if not isinstance(result, dict):
            raise ApiError("invalid_response", transient=True)
        code = result.get("statusCode")
        message = result.get("message")
        if code in (401, 429) or (isinstance(message, str) and message.strip().lower() == "unauthorized"):
            self._suspend("api_unauthorized_or_rate_limit", 3600)
        if type(code) is not int:
            raise ApiError("invalid_response", transient=True)
        if code != 100:
            raise ApiError(f"api_{code}", transient=code in (161, 171, 190))
        body = result.get("body")
        if not isinstance(body, dict):
            raise ApiError("invalid_body", transient=True)
        return body

    def _suspend(self, code, seconds):
        self.budget.suspend(seconds)
        raise ApiError(code, cooldown=seconds)

    def devices(self):
        body = self._get("/devices")
        devices = []
        for key in ("deviceList", "infraredRemoteList"):
            items = body.get(key, [] if key == "infraredRemoteList" else None)
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ApiError("invalid_device_list")
            devices.extend(items)
        return devices

    def status(self, device_id):
        body = self._get(f"/devices/{quote(device_id, safe='')}/status")
        if body.get("deviceId", device_id) != device_id:
            raise ApiError("unexpected_device")
        return body
