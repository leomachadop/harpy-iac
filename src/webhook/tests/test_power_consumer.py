"""Delayed power-cut consumer Lambda (power_consumer.py)."""

from __future__ import annotations

import json
import logging

import pytest

import power_consumer
import power_store
import tuya_client
from helpers import (
    POWER_STATE_PARAM,
    FakeAwsClientError,
    FakeSsmClient,
)

REQUEST_ID = "55555555-5555-4555-8555-555555555555"
OTHER_ID = "66666666-6666-4666-8666-666666666666"


class FakeConsumerClock:
    def __init__(self, now: float = 1_700_000_500.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeTurnOffTuya:
    def __init__(self, error: BaseException | None = None):
        self.error = error
        self.off_calls = 0

    def turn_off(self) -> None:
        self.off_calls += 1
        if self.error is not None:
            raise self.error


def seeded_state(**overrides):
    state = {
        "active_request_id": REQUEST_ID,
        "status": "scheduled",
        "requested_at": 1_700_000_000,
        "cancelled_at": None,
        "updated_at": 1_700_000_100,
    }
    state.update(overrides)
    return state


def make_consumer(state=None, *, tuya_error=None, write_failure=None, state_load_error=False):
    if state is None:
        parameters = {POWER_STATE_PARAM: "{}"}
    else:
        parameters = {POWER_STATE_PARAM: json.dumps(state)}
    failures = (
        {POWER_STATE_PARAM: FakeAwsClientError("AccessDenied", 403)}
        if state_load_error
        else None
    )
    ssm = FakeSsmClient(parameters, failures=failures, write_failure=write_failure)
    tuya = FakeTurnOffTuya(error=tuya_error)
    deps = power_consumer.PowerConsumerDependencies(
        state_store=power_store.PowerStateStore(ssm, POWER_STATE_PARAM),
        tuya=tuya,
        clock=FakeConsumerClock(),
    )
    return deps, ssm, tuya


def sqs_event(body, *extra_bodies):
    bodies = [body, *extra_bodies]
    records = []
    for index, item in enumerate(bodies):
        raw = item if isinstance(item, str) else json.dumps(item)
        records.append({"messageId": f"m-{index}", "body": raw})
    return {"Records": records}


def delay_body(**overrides):
    body = {
        "v": 1,
        "action": "switch_off",
        "request_id": REQUEST_ID,
        "delay_seconds": 180,
        "scheduled_at": 1_700_000_180,
    }
    body.update(overrides)
    return body


def test_consumer_turns_switch_off_and_marks_completed(caplog):
    caplog.set_level(logging.DEBUG)
    deps, ssm, tuya = make_consumer(seeded_state())
    power_consumer.set_dependencies(deps)

    result = power_consumer.lambda_handler(sqs_event(delay_body()), None)

    assert result == {"ok": True}
    assert tuya.off_calls == 1
    assert ssm.state() == {
        "active_request_id": REQUEST_ID,
        "status": "completed",
        "requested_at": 1_700_000_000,
        "cancelled_at": None,
        "updated_at": 1_700_000_500,
    }
    assert f"power_switch_off_completed request_id={REQUEST_ID} status=completed" in caplog.text


def test_consumer_aborts_when_request_cancelled(caplog):
    caplog.set_level(logging.DEBUG)
    deps, ssm, tuya = make_consumer(
        seeded_state(status="cancelled", cancelled_at=1_700_000_200)
    )
    power_consumer.set_dependencies(deps)

    result = power_consumer.lambda_handler(sqs_event(delay_body()), None)

    assert result == {"ok": True}
    assert tuya.off_calls == 0
    assert ssm.state()["status"] == "cancelled"
    assert ssm.put_calls == []
    assert f"power_switch_off_aborted request_id={REQUEST_ID} reason=cancelled" in caplog.text


def test_consumer_aborts_when_request_was_superseded(caplog):
    caplog.set_level(logging.DEBUG)
    deps, _ssm, tuya = make_consumer(seeded_state(active_request_id=OTHER_ID))
    power_consumer.set_dependencies(deps)

    power_consumer.lambda_handler(sqs_event(delay_body()), None)

    assert tuya.off_calls == 0
    assert "reason=request_mismatch" in caplog.text


@pytest.mark.parametrize("status", ["requested", "completed", None, "unknown"])
def test_consumer_aborts_when_state_is_not_scheduled(status, caplog):
    caplog.set_level(logging.DEBUG)
    deps, _ssm, tuya = make_consumer(seeded_state(status=status))
    power_consumer.set_dependencies(deps)

    power_consumer.lambda_handler(sqs_event(delay_body()), None)

    assert tuya.off_calls == 0
    assert "reason=not_scheduled" in caplog.text


def test_consumer_aborts_when_state_is_empty(caplog):
    caplog.set_level(logging.DEBUG)
    deps, _ssm, tuya = make_consumer({})
    power_consumer.set_dependencies(deps)

    power_consumer.lambda_handler(sqs_event(delay_body()), None)

    assert tuya.off_calls == 0
    assert "reason=request_mismatch" in caplog.text


@pytest.mark.parametrize(
    ("body", "expected_log"),
    [
        ("{not-json", "power_consumer_payload_invalid reason=invalid_json"),
        ({"v": 1, "action": "unknown", "request_id": REQUEST_ID}, "power_consumer_unknown_action"),
        ({"v": 2, "action": "switch_off", "request_id": REQUEST_ID}, "reason=unsupported_version"),
        ({"v": 1, "action": "switch_off", "request_id": "nope"}, "reason=invalid_request_id"),
        (["not", "object"], "reason=invalid_json"),
    ],
)
def test_consumer_logs_and_ignores_invalid_or_unknown_payloads(body, expected_log, caplog):
    caplog.set_level(logging.DEBUG)
    deps, _ssm, tuya = make_consumer(seeded_state())
    power_consumer.set_dependencies(deps)

    power_consumer.lambda_handler(sqs_event(body), None)

    assert tuya.off_calls == 0
    assert expected_log in caplog.text


def test_consumer_tuya_failure_logs_and_reraises_for_sqs_retry(caplog):
    caplog.set_level(logging.DEBUG)
    deps, ssm, tuya = make_consumer(
        seeded_state(),
        tuya_error=tuya_client.TuyaError("tuya_http_error", status_code=502),
    )
    power_consumer.set_dependencies(deps)

    with pytest.raises(tuya_client.TuyaError):
        power_consumer.lambda_handler(sqs_event(delay_body()), None)

    assert tuya.off_calls == 1
    assert ssm.state()["status"] == "scheduled"
    assert "power_switch_off_failed stage=tuya" in caplog.text
    assert "status_code=502" in caplog.text


def test_consumer_state_load_failure_logs_and_reraises(caplog):
    caplog.set_level(logging.DEBUG)
    deps, _ssm, tuya = make_consumer(seeded_state(), state_load_error=True)
    power_consumer.set_dependencies(deps)

    with pytest.raises(FakeAwsClientError):
        power_consumer.lambda_handler(sqs_event(delay_body()), None)

    assert tuya.off_calls == 0
    assert "power_switch_off_failed stage=state_load" in caplog.text


def test_consumer_state_save_failure_after_switch_off_logs_and_reraises(caplog):
    caplog.set_level(logging.DEBUG)
    deps, _ssm, tuya = make_consumer(
        seeded_state(),
        write_failure=FakeAwsClientError("AccessDenied", 403),
    )
    power_consumer.set_dependencies(deps)

    with pytest.raises(FakeAwsClientError):
        power_consumer.lambda_handler(sqs_event(delay_body()), None)

    assert tuya.off_calls == 1
    assert "power_switch_off_failed stage=state_save" in caplog.text


def test_consumer_handles_batch_of_records():
    deps, _ssm, tuya = make_consumer(seeded_state())
    power_consumer.set_dependencies(deps)

    result = power_consumer.lambda_handler(
        sqs_event(delay_body(), {"v": 1, "action": "unknown"}), None
    )

    assert result == {"ok": True}
    assert tuya.off_calls == 1


def test_consumer_rejects_empty_event(caplog):
    caplog.set_level(logging.DEBUG)
    deps, _ssm, tuya = make_consumer(seeded_state())
    power_consumer.set_dependencies(deps)

    result = power_consumer.lambda_handler({}, None)

    assert result == {"ok": True}
    assert tuya.off_calls == 0
    assert "power_consumer_event_invalid" in caplog.text


def test_consumer_build_dependencies_wires_environment(monkeypatch):
    ssm = FakeSsmClient({POWER_STATE_PARAM: json.dumps(seeded_state())})
    monkeypatch.setattr(power_consumer.boto3, "client", lambda service: ssm)
    monkeypatch.setenv("POWER_STATE_PARAM", POWER_STATE_PARAM)
    monkeypatch.setenv("TUYA_CLIENT_ID", "client-id")
    monkeypatch.setenv("TUYA_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("TUYA_DEVICE_ID", "device-id")
    monkeypatch.delenv("TUYA_BASE_URL", raising=False)

    deps = power_consumer.get_dependencies()

    assert deps.state_store.load()["active_request_id"] == REQUEST_ID
    assert deps.tuya.client_id == "client-id"
    assert deps.tuya.device_id == "device-id"
    assert deps.tuya.base_url == tuya_client.DEFAULT_TUYA_BASE_URL
