"""Minimal Tuya Cloud API client using only the standard library.

Official HMAC-SHA256 signature (Western America region by default):
    stringToSign = METHOD + "\n" + sha256(body) + "\n\n" + path(+sorted query)
    sign = HMAC-SHA256(client_id + access_token + t + stringToSign, secret).upper()

Endpoints used:
- GET  /v1.0/token?grant_type=1                    -> access_token
- GET  /v1.0/devices/{device_id}/status            -> status (switch_1)
- POST /v1.0/devices/{device_id}/commands          -> {"commands": [...]}
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

DEFAULT_TUYA_BASE_URL = "https://openapi.tuyaus.com"  # Western America
TOKEN_PATH = "/v1.0/token"
SWITCH_CODE = "switch_1"
TOKEN_INVALID_CODE = 1010
TOKEN_REFRESH_MARGIN_SECONDS = 60
DEFAULT_TIMEOUT_SECONDS = 5


class TuyaError(Exception):
    """Tuya integration error. Carries no payload, token or credentials."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TuyaClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        device_id: str,
        *,
        base_url: str = DEFAULT_TUYA_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
        clock: Callable[[], float] = time.monotonic,
        wall_clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.client_id = client_id
        self.device_id = device_id
        self.base_url = base_url.rstrip("/")
        self._client_secret = client_secret
        self._timeout_seconds = timeout_seconds
        self._urlopen = urlopen
        self._clock = clock
        self._wall_clock_ms = wall_clock_ms
        self._access_token: str | None = None
        self._token_expires_at = 0.0

    def get_switch_state(self) -> bool:
        """Return the current state of switch_1 (True = on)."""
        result = self._request("GET", f"/v1.0/devices/{self.device_id}/status")
        if not isinstance(result, list):
            raise TuyaError("tuya_unexpected_status_payload")
        for item in result:
            if isinstance(item, dict) and item.get("code") == SWITCH_CODE:
                value = item.get("value")
                if isinstance(value, bool):
                    return value
                raise TuyaError("tuya_unexpected_switch_value")
        raise TuyaError("tuya_switch_1_not_found")

    def turn_on(self) -> None:
        """Turn the device's switch_1 on."""
        self._set_switch(True)

    def turn_off(self) -> None:
        """Turn the device's switch_1 off (delayed power cut)."""
        self._set_switch(False)

    def _set_switch(self, value: bool) -> None:
        body = {"commands": [{"code": SWITCH_CODE, "value": value}]}
        result = self._request("POST", f"/v1.0/devices/{self.device_id}/commands", body=body)
        if result is not True:
            raise TuyaError("tuya_command_rejected")

    def ensure_switch_on(self) -> bool:
        """Ensure switch_1 is on.

        Returns True if the device was already on (nothing was sent),
        or False if the command to turn it on had to be sent.
        """
        if self.get_switch_state():
            return True
        self.turn_on()
        return False

    # --- HTTP / signature ---

    def _get_access_token(self) -> str:
        now = self._clock()
        if self._access_token and now < self._token_expires_at:
            return self._access_token

        payload = self._raw_request(
            "GET",
            TOKEN_PATH,
            params={"grant_type": "1"},
            access_token="",
        )
        if payload.get("success") is not True:
            raise TuyaError("tuya_token_rejected", status_code=_int_or_none(payload.get("code")))
        result = payload.get("result")
        if not isinstance(result, dict):
            raise TuyaError("tuya_invalid_token_response")
        token = result.get("access_token")
        if not isinstance(token, str) or not token:
            raise TuyaError("tuya_missing_access_token")

        expire_seconds = result.get("expire_time", result.get("expire", 0))
        if not isinstance(expire_seconds, (int, float)) or expire_seconds <= 0:
            expire_seconds = 0
        self._access_token = token
        self._token_expires_at = now + max(
            0.0, float(expire_seconds) - TOKEN_REFRESH_MARGIN_SECONDS
        )
        return token

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        for attempt in range(2):
            access_token = self._get_access_token()
            payload = self._raw_request(method, path, body=body, access_token=access_token)
            if payload.get("success") is True:
                return payload.get("result")

            code = payload.get("code")
            if code == TOKEN_INVALID_CODE and attempt == 0:
                # Expired/invalid token: clear the cache and retry once with a new token.
                self._access_token = None
                self._token_expires_at = 0.0
                continue
            raise TuyaError("tuya_api_error", status_code=_int_or_none(code))

        raise TuyaError("tuya_request_failed")

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        access_token: str = "",
    ) -> dict[str, Any]:
        query = ""
        if params:
            query = "?" + "&".join(f"{key}={params[key]}" for key in sorted(params))
        signed_path = path + query

        # The body must be serialized once: the same text goes into the
        # signature (sha256) and into the HTTP request.
        body_str = "" if body is None else json.dumps(body)
        timestamp_ms = self._wall_clock_ms()

        content_hash = hashlib.sha256(body_str.encode("utf-8")).hexdigest()
        string_to_sign = f"{method}\n{content_hash}\n\n{signed_path}"
        message = f"{self.client_id}{access_token}{timestamp_ms}{string_to_sign}"
        sign = hmac.new(
            self._client_secret.encode("utf-8"),
            message.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest().upper()

        headers = {
            "client_id": self.client_id,
            "sign": sign,
            "sign_method": "HMAC-SHA256",
            "t": str(timestamp_ms),
            "access_token": access_token,
        }
        data: bytes | None = None
        if body is not None:
            data = body_str.encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = urllib.request.Request(
            self.base_url + signed_path,
            data=data,
            headers=headers,
            method=method,
        )
        status_code = 200
        try:
            with self._urlopen(request, timeout=self._timeout_seconds) as response:
                status_code = getattr(response, "status", 200)
                raw_body = response.read()
        except urllib.error.HTTPError as exc:
            raise TuyaError("tuya_http_error", status_code=exc.code) from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise TuyaError("tuya_network_error") from exc

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise TuyaError("tuya_invalid_json", status_code=status_code) from None
        if not isinstance(payload, dict):
            raise TuyaError("tuya_unexpected_response", status_code=status_code)
        return payload


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
