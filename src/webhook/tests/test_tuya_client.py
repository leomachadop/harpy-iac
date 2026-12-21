import hashlib
import hmac
import json
import urllib.error

import pytest

import tuya_client
from helpers import FakeClock, FakeResponse, FakeUrlOpen, get_header

CLIENT_ID = "client-id-123"
CLIENT_SECRET = "client-secret-xyz"
DEVICE_ID = "device-abc"
START_MS = 1_700_000_000_000


def response(payload, status=200):
    return FakeResponse(status, json.dumps(payload).encode("utf-8"))


def token_ok(token="token-1", expire_time=7200):
    result = {"access_token": token}
    if expire_time is not None:
        result["expire_time"] = expire_time
    return response({"success": True, "t": START_MS, "result": result})


def status_ok(value=True):
    return response(
        {"success": True, "t": START_MS, "result": [{"code": "switch_1", "value": value}]}
    )


def command_ok(result_value=True):
    return response({"success": True, "t": START_MS, "result": result_value})


def make_client(urlopen, clock=None, **kwargs):
    clock = clock or FakeClock()
    client = tuya_client.TuyaClient(
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        device_id=DEVICE_ID,
        urlopen=urlopen,
        clock=clock,
        wall_clock_ms=lambda: int(clock() * 1000),
        **kwargs,
    )
    return client, clock


def expected_sign(*, access_token, method, path, body_str="", timestamp_ms=START_MS):
    content_hash = hashlib.sha256(body_str.encode("utf-8")).hexdigest()
    string_to_sign = f"{method}\n{content_hash}\n\n{path}"
    message = f"{CLIENT_ID}{access_token}{timestamp_ms}{string_to_sign}"
    return hmac.new(
        CLIENT_SECRET.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest().upper()


def test_default_base_url_is_western_america():
    client, _ = make_client(FakeUrlOpen([]))

    assert tuya_client.DEFAULT_TUYA_BASE_URL == "https://openapi.tuyaus.com"
    assert client.base_url == "https://openapi.tuyaus.com"


def test_get_switch_state_signs_token_and_status_requests():
    urlopen = FakeUrlOpen([token_ok("access-token-1"), status_ok(True)])
    client, _ = make_client(urlopen)

    assert client.get_switch_state() is True
    assert len(urlopen.requests) == 2

    token_request, status_request = urlopen.requests

    assert token_request.full_url == "https://openapi.tuyaus.com/v1.0/token?grant_type=1"
    assert token_request.get_method() == "GET"
    assert get_header(token_request, "client_id") == CLIENT_ID
    assert get_header(token_request, "t") == str(START_MS)
    assert get_header(token_request, "sign_method") == "HMAC-SHA256"
    assert get_header(token_request, "access_token") == ""
    assert get_header(token_request, "sign") == expected_sign(
        access_token="",
        method="GET",
        path="/v1.0/token?grant_type=1",
    )

    status_path = f"/v1.0/devices/{DEVICE_ID}/status"
    assert status_request.full_url == f"https://openapi.tuyaus.com{status_path}"
    assert status_request.get_method() == "GET"
    assert status_request.data is None
    assert get_header(status_request, "access_token") == "access-token-1"
    assert get_header(status_request, "sign") == expected_sign(
        access_token="access-token-1",
        method="GET",
        path=status_path,
    )


def test_get_switch_state_returns_false_when_switch_is_off():
    urlopen = FakeUrlOpen([token_ok(), status_ok(False)])
    client, _ = make_client(urlopen)

    assert client.get_switch_state() is False


def test_turn_on_posts_signed_commands_body():
    urlopen = FakeUrlOpen([token_ok("access-token-1"), command_ok(True)])
    client, _ = make_client(urlopen)

    client.turn_on()

    request = urlopen.requests[1]
    commands_path = f"/v1.0/devices/{DEVICE_ID}/commands"
    body_str = request.data.decode("utf-8")

    assert request.full_url == f"https://openapi.tuyaus.com{commands_path}"
    assert request.get_method() == "POST"
    assert body_str == '{"commands": [{"code": "switch_1", "value": true}]}'
    assert get_header(request, "Content-Type") == "application/json"
    assert get_header(request, "access_token") == "access-token-1"
    assert get_header(request, "sign") == expected_sign(
        access_token="access-token-1",
        method="POST",
        path=commands_path,
        body_str=body_str,
    )


def test_ensure_switch_on_returns_true_and_skips_command_when_already_on():
    urlopen = FakeUrlOpen([token_ok(), status_ok(True)])
    client, _ = make_client(urlopen)

    assert client.ensure_switch_on() is True
    assert len(urlopen.requests) == 2
    assert all(request.get_method() == "GET" for request in urlopen.requests)


def test_ensure_switch_on_returns_false_and_turns_on_when_off():
    urlopen = FakeUrlOpen([token_ok(), status_ok(False), command_ok(True)])
    client, _ = make_client(urlopen)

    assert client.ensure_switch_on() is False
    assert len(urlopen.requests) == 3
    assert urlopen.requests[2].get_method() == "POST"
    assert json.loads(urlopen.requests[2].data.decode("utf-8")) == {
        "commands": [{"code": "switch_1", "value": True}]
    }


def test_token_is_cached_between_requests():
    urlopen = FakeUrlOpen([token_ok(), status_ok(True), status_ok(False)])
    client, _ = make_client(urlopen)

    assert client.get_switch_state() is True
    assert client.get_switch_state() is False

    token_requests = [r for r in urlopen.requests if "/v1.0/token" in r.full_url]
    assert len(token_requests) == 1
    assert len(urlopen.requests) == 3


def test_token_is_refreshed_after_expiry():
    clock = FakeClock()
    urlopen = FakeUrlOpen(
        [
            token_ok("token-old", expire_time=120),
            status_ok(True),
            status_ok(True),
            token_ok("token-new", expire_time=120),
            status_ok(True),
        ]
    )
    client, _ = make_client(urlopen, clock=clock)

    assert client.get_switch_state() is True

    # expire_time=120 with a 60s margin => refreshes at 60s.
    clock.advance(59)
    assert client.get_switch_state() is True
    assert get_header(urlopen.requests[2], "access_token") == "token-old"

    clock.advance(1)
    assert client.get_switch_state() is True
    assert get_header(urlopen.requests[4], "access_token") == "token-new"

    token_requests = [r for r in urlopen.requests if "/v1.0/token" in r.full_url]
    assert len(token_requests) == 2


def test_token_expire_field_is_supported():
    urlopen = FakeUrlOpen(
        [
            response(
                {
                    "success": True,
                    "t": START_MS,
                    "result": {"access_token": "token-1", "expire": 120},
                }
            ),
            status_ok(True),
            status_ok(True),
        ]
    )
    client, clock = make_client(urlopen)

    assert client.get_switch_state() is True
    clock.advance(30)
    assert client.get_switch_state() is True

    token_requests = [r for r in urlopen.requests if "/v1.0/token" in r.full_url]
    assert len(token_requests) == 1


def test_token_invalid_code_refetches_token_and_retries_once():
    urlopen = FakeUrlOpen(
        [
            token_ok("token-old"),
            response({"success": False, "code": 1010, "msg": "token invalid"}),
            token_ok("token-new"),
            status_ok(True),
        ]
    )
    client, _ = make_client(urlopen)

    assert client.get_switch_state() is True
    assert len(urlopen.requests) == 4
    assert get_header(urlopen.requests[3], "access_token") == "token-new"


def test_token_invalid_code_twice_raises_tuya_error():
    urlopen = FakeUrlOpen(
        [
            token_ok("token-old"),
            response({"success": False, "code": 1010}),
            token_ok("token-new"),
            response({"success": False, "code": 1010}),
        ]
    )
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError) as excinfo:
        client.get_switch_state()

    assert excinfo.value.status_code == 1010
    assert len(urlopen.requests) == 4


def test_missing_switch_1_raises_tuya_error():
    urlopen = FakeUrlOpen(
        [
            token_ok(),
            response(
                {
                    "success": True,
                    "result": [{"code": "switch_led", "value": True}],
                }
            ),
        ]
    )
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError) as excinfo:
        client.get_switch_state()

    assert excinfo.value.status_code is None


def test_non_bool_switch_value_raises_tuya_error():
    urlopen = FakeUrlOpen(
        [
            token_ok(),
            response({"success": True, "result": [{"code": "switch_1", "value": 1}]}),
        ]
    )
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError):
        client.get_switch_state()


def test_status_payload_not_a_list_raises_tuya_error():
    urlopen = FakeUrlOpen([token_ok(), response({"success": True, "result": {"switch_1": True}})])
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError):
        client.get_switch_state()


def test_http_error_raises_tuya_error_with_status_code():
    urlopen = FakeUrlOpen(
        [
            urllib.error.HTTPError(
                "https://openapi.tuyaus.com/v1.0/token?grant_type=1",
                401,
                "Unauthorized",
                {},
                None,
            )
        ]
    )
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError) as excinfo:
        client.get_switch_state()

    assert excinfo.value.status_code == 401
    assert CLIENT_SECRET not in str(excinfo.value)


def test_network_error_raises_tuya_error_without_status_code():
    urlopen = FakeUrlOpen([urllib.error.URLError("dns failure")])
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError) as excinfo:
        client.get_switch_state()

    assert excinfo.value.status_code is None


def test_api_error_raises_tuya_error_with_business_code():
    urlopen = FakeUrlOpen(
        [
            token_ok(),
            response({"success": False, "code": 28841105, "msg": "device not found"}),
        ]
    )
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError) as excinfo:
        client.get_switch_state()

    assert excinfo.value.status_code == 28841105
    assert "device not found" not in str(excinfo.value)


def test_token_rejected_raises_tuya_error_with_code():
    urlopen = FakeUrlOpen(
        [response({"success": False, "code": 1004, "msg": "client id invalid"})]
    )
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError) as excinfo:
        client.get_switch_state()

    assert excinfo.value.status_code == 1004
    assert len(urlopen.requests) == 1


def test_token_without_access_token_raises_tuya_error():
    urlopen = FakeUrlOpen([response({"success": True, "result": {}})])
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError):
        client.get_switch_state()


def test_invalid_json_response_raises_tuya_error_with_http_status():
    urlopen = FakeUrlOpen([FakeResponse(200, b"not-json")])
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError) as excinfo:
        client.get_switch_state()

    assert excinfo.value.status_code == 200


def test_turn_on_result_false_raises_tuya_error():
    urlopen = FakeUrlOpen([token_ok(), command_ok(False)])
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError):
        client.turn_on()


def test_turn_off_posts_signed_switch_false_command():
    urlopen = FakeUrlOpen([token_ok("access-token-1"), command_ok(True)])
    client, _ = make_client(urlopen)

    client.turn_off()

    request = urlopen.requests[1]
    commands_path = f"/v1.0/devices/{DEVICE_ID}/commands"
    body_str = request.data.decode("utf-8")

    assert request.full_url == f"https://openapi.tuyaus.com{commands_path}"
    assert request.get_method() == "POST"
    assert body_str == '{"commands": [{"code": "switch_1", "value": false}]}'
    assert get_header(request, "access_token") == "access-token-1"
    assert get_header(request, "sign") == expected_sign(
        access_token="access-token-1",
        method="POST",
        path=commands_path,
        body_str=body_str,
    )


def test_turn_off_result_false_raises_tuya_error():
    urlopen = FakeUrlOpen([token_ok(), command_ok(False)])
    client, _ = make_client(urlopen)

    with pytest.raises(tuya_client.TuyaError):
        client.turn_off()


def test_custom_base_url_is_normalized():
    urlopen = FakeUrlOpen([token_ok(), status_ok(True)])
    client, _ = make_client(urlopen, base_url="https://openapi.tuyaeu.com/")

    assert client.get_switch_state() is True
    assert client.base_url == "https://openapi.tuyaeu.com"
    assert urlopen.requests[0].full_url == "https://openapi.tuyaeu.com/v1.0/token?grant_type=1"
