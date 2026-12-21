"""Authenticated /power/* routes: Bearer auth separation, schedule-off and cancel-off."""

from __future__ import annotations

import json
import logging

import pytest

import handler
from helpers import (
    TEST_CONTROL_QUEUE_URL,
    TEST_POWER_API_TOKEN,
    TEST_POWER_DELAY_QUEUE_URL,
    TEST_WEBHOOK_SECRET,
    FakeAwsClientError,
    make_deps,
    make_event,
    make_power_event,
    make_update,
)

REQUEST_ID = "33333333-3333-4333-8333-333333333333"
OTHER_ID = "44444444-4444-4444-8444-444444444444"


def invoke(harness, event):
    harness.use()
    return handler.lambda_handler(event, None)


def body_of(response):
    return json.loads(response["body"])


def seeded_state(**overrides):
    state = {
        "active_request_id": REQUEST_ID,
        "status": "requested",
        "requested_at": 1_699_999_000,
        "cancelled_at": None,
        "updated_at": 1_699_999_000,
    }
    state.update(overrides)
    return state


# --- Auth separation ---


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer"},
        {"Authorization": f"Bearer {TEST_WEBHOOK_SECRET}"},
        {"x-telegram-bot-api-secret-token": TEST_WEBHOOK_SECRET},
        {"x-telegram-bot-api-secret-token": TEST_POWER_API_TOKEN},
        {"Authorization": "Bearer non-ascii-token-ç"},
    ],
)
def test_power_routes_reject_missing_invalid_or_crossed_credentials(headers):
    harness = make_deps(users={"111": "admin"}, power_state=seeded_state())
    event = make_power_event(
        "/power/schedule-off",
        {"request_id": REQUEST_ID},
        headers=headers,
    )

    response = invoke(harness, event)

    assert response["statusCode"] == 401
    assert body_of(response) == {"ok": False, "error": "unauthorized"}
    assert harness.sqs.sent == []
    assert harness.ssm.put_calls == []
    assert harness.tuya.switch_calls == 0


def test_power_routes_accept_bearer_token_case_insensitive_header():
    harness = make_deps(power_state=seeded_state())
    event = make_power_event(
        "/power/schedule-off",
        {"request_id": REQUEST_ID},
        headers={"authorization": f"bearer {TEST_POWER_API_TOKEN}"},
    )

    response = invoke(harness, event)

    assert response["statusCode"] == 200
    assert body_of(response)["status"] == "scheduled"


def test_telegram_route_does_not_accept_power_bearer_token():
    harness = make_deps(users={"111": "admin"})
    event = make_event(
        make_update(text="hello"),
        headers={
            "Authorization": f"Bearer {TEST_POWER_API_TOKEN}",
            "X-Telegram-Bot-Api-Secret-Token": TEST_POWER_API_TOKEN,
        },
    )

    response = invoke(harness, event)

    assert response["statusCode"] == 403
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0


def test_telegram_route_rejects_power_token_in_secret_header():
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(), secret=TEST_POWER_API_TOKEN))

    assert response["statusCode"] == 403
    assert harness.sqs.sent == []


def test_power_route_returns_503_when_token_parameter_read_fails(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        power_state=seeded_state(),
        ssm_failures={"/harpy-bot/power-api-token": FakeAwsClientError("Throttling", 400)},
    )

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 503
    assert body_of(response) == {"ok": False, "error": "power_api_unavailable"}
    assert harness.sqs.sent == []
    assert TEST_POWER_API_TOKEN not in caplog.text


def test_power_route_returns_503_when_token_parameter_is_empty():
    harness = make_deps(power_state=seeded_state(), power_api_token="")

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 503
    assert harness.sqs.sent == []


def test_power_route_rejects_non_post_with_405():
    harness = make_deps(power_state=seeded_state())

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}, method="GET"),
    )

    assert response["statusCode"] == 405
    assert response["headers"]["Allow"] == "POST"
    assert harness.sqs.sent == []


def test_power_unknown_route_returns_404_after_auth():
    harness = make_deps(power_state=seeded_state())

    response = invoke(harness, make_power_event("/power/unknown", {}))

    assert response["statusCode"] == 404
    assert body_of(response) == {"ok": False, "error": "not_found"}


# --- POST /power/schedule-off ---


def test_schedule_off_default_delay_persists_scheduled_state_and_enqueues_delayed():
    harness = make_deps(power_state=seeded_state())

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 200
    assert body_of(response) == {
        "ok": True,
        "status": "scheduled",
        "request_id": REQUEST_ID,
        "delay_seconds": 180,
    }
    assert harness.ssm.state() == {
        "active_request_id": REQUEST_ID,
        "status": "scheduled",
        "requested_at": 1_699_999_000,
        "cancelled_at": None,
        "updated_at": 1_700_000_000,
    }
    assert len(harness.sqs.sent) == 1
    sent = harness.sqs.sent[0]
    assert sent["QueueUrl"] == TEST_POWER_DELAY_QUEUE_URL
    assert sent["QueueUrl"] != TEST_CONTROL_QUEUE_URL
    assert sent["DelaySeconds"] == 180
    assert json.loads(sent["MessageBody"]) == {
        "v": 1,
        "action": "switch_off",
        "request_id": REQUEST_ID,
        "delay_seconds": 180,
        "scheduled_at": 1_700_000_180,
    }


def test_schedule_off_accepts_custom_delay_and_trailing_slash():
    harness = make_deps(power_state=seeded_state())

    response = invoke(
        harness,
        make_power_event(
            "/power/schedule-off/",
            {"request_id": REQUEST_ID, "delay_seconds": 900},
        ),
    )

    assert response["statusCode"] == 200
    assert body_of(response)["delay_seconds"] == 900
    assert harness.sqs.sent[0]["DelaySeconds"] == 900


@pytest.mark.parametrize("delay", [0, -1, 901, 1000, "180", True, 1.5, None])
def test_schedule_off_rejects_invalid_delay(delay):
    harness = make_deps(power_state=seeded_state())
    body = {"request_id": REQUEST_ID, "delay_seconds": delay}

    response = invoke(harness, make_power_event("/power/schedule-off", body))

    assert response["statusCode"] == 400
    assert body_of(response) == {"ok": False, "error": "invalid_delay_seconds"}
    assert harness.sqs.sent == []
    assert harness.ssm.put_calls == []


@pytest.mark.parametrize("request_id", [None, "", "not-a-uuid", 123, True])
def test_schedule_off_rejects_invalid_request_id(request_id):
    harness = make_deps(power_state=seeded_state())

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": request_id}),
    )

    assert response["statusCode"] == 400
    assert body_of(response) == {"ok": False, "error": "invalid_request_id"}
    assert harness.sqs.sent == []


@pytest.mark.parametrize("raw_body", ["{not-json", "[]", ""])
def test_schedule_off_rejects_invalid_json_body(raw_body):
    harness = make_deps(power_state=seeded_state())

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", raw_body=raw_body),
    )

    assert response["statusCode"] == 400
    assert body_of(response) == {"ok": False, "error": "invalid_json"}
    assert harness.sqs.sent == []


def test_schedule_off_rejects_cancelled_request_without_enqueue(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        power_state=seeded_state(status="cancelled", cancelled_at=1_699_999_500)
    )

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 409
    assert body_of(response) == {"ok": False, "error": "request_cancelled"}
    assert harness.sqs.sent == []
    assert harness.ssm.state()["status"] == "cancelled"
    assert "power_schedule_off outcome=rejected reason=request_cancelled" in caplog.text


def test_schedule_off_rejects_superseded_request():
    harness = make_deps(
        power_state={
            "active_request_id": OTHER_ID,
            "status": "requested",
            "requested_at": 1_700_000_000,
            "cancelled_at": None,
            "updated_at": 1_700_000_000,
            "superseded_request_ids": [REQUEST_ID],
        }
    )

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 409
    assert body_of(response) == {"ok": False, "error": "request_superseded"}
    assert harness.sqs.sent == []
    assert harness.ssm.state()["status"] == "requested"


def test_schedule_off_rejects_divergent_request_id():
    harness = make_deps(power_state=seeded_state(active_request_id=OTHER_ID))

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 409
    assert body_of(response) == {"ok": False, "error": "request_mismatch"}
    assert harness.sqs.sent == []


def test_schedule_off_rejects_when_no_request_is_stored():
    harness = make_deps(power_state={})

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 409
    assert body_of(response) == {"ok": False, "error": "no_active_request"}
    assert harness.sqs.sent == []


def test_schedule_off_rejects_completed_request():
    harness = make_deps(power_state=seeded_state(status="completed"))

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 409
    assert body_of(response) == {"ok": False, "error": "request_completed"}
    assert harness.sqs.sent == []


def test_schedule_off_is_idempotent_when_already_scheduled():
    harness = make_deps(power_state=seeded_state(status="scheduled"))

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 200
    assert body_of(response) == {
        "ok": True,
        "status": "scheduled",
        "request_id": REQUEST_ID,
        "already_scheduled": True,
    }
    assert harness.sqs.sent == []


def test_schedule_off_enqueue_failure_reverts_state_to_requested(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        power_state=seeded_state(),
        sqs_error=FakeAwsClientError("AccessDenied", 403),
    )

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 500
    assert body_of(response) == {"ok": False, "error": "enqueue_failed"}
    assert harness.ssm.state()["status"] == "requested"
    assert "action=sqs_send_power_schedule" in caplog.text


def test_schedule_off_state_save_failure_does_not_enqueue():
    harness = make_deps(
        power_state=seeded_state(),
        power_write_failure=FakeAwsClientError("AccessDenied", 403),
    )

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 500
    assert body_of(response) == {"ok": False, "error": "state_unavailable"}
    assert harness.sqs.sent == []


def test_schedule_off_after_pccancel_is_rejected():
    harness = make_deps(users={"111": "admin"}, power_state=seeded_state())

    invoke(harness, make_event(make_update(text="/pccancel", from_id=111)))
    assert harness.ssm.state()["status"] == "cancelled"
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_CONTROL_QUEUE_URL

    response = invoke(
        harness,
        make_power_event("/power/schedule-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 409
    assert body_of(response) == {"ok": False, "error": "request_cancelled"}
    assert len(harness.sqs.sent) == 1  # only the earlier pc_cancel


# --- POST /power/cancel-off ---


def test_cancel_off_marks_scheduled_request_cancelled():
    harness = make_deps(power_state=seeded_state(status="scheduled"))

    response = invoke(
        harness,
        make_power_event("/power/cancel-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 200
    assert body_of(response) == {
        "ok": True,
        "status": "cancelled",
        "request_id": REQUEST_ID,
    }
    assert harness.ssm.state() == {
        "active_request_id": REQUEST_ID,
        "status": "cancelled",
        "requested_at": 1_699_999_000,
        "cancelled_at": 1_700_000_000,
        "updated_at": 1_700_000_000,
    }
    assert harness.sqs.sent == []
    assert harness.tuya.switch_calls == 0


def test_cancel_off_is_idempotent_and_keeps_cancelled_at():
    harness = make_deps(
        power_state=seeded_state(status="cancelled", cancelled_at=1_699_999_800)
    )

    response = invoke(
        harness,
        make_power_event("/power/cancel-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 200
    state = harness.ssm.state()
    assert state["status"] == "cancelled"
    assert state["cancelled_at"] == 1_699_999_800
    assert state["updated_at"] == 1_700_000_000


def test_cancel_off_rejects_mismatched_request_without_touching_state():
    harness = make_deps(power_state=seeded_state(active_request_id=OTHER_ID))

    response = invoke(
        harness,
        make_power_event("/power/cancel-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 409
    assert body_of(response) == {"ok": False, "error": "request_mismatch"}
    assert harness.ssm.state()["status"] == "requested"


def test_cancel_off_rejects_completed_request():
    harness = make_deps(power_state=seeded_state(status="completed"))

    response = invoke(
        harness,
        make_power_event("/power/cancel-off", {"request_id": REQUEST_ID}),
    )

    assert response["statusCode"] == 409
    assert body_of(response) == {"ok": False, "error": "request_completed"}


def test_cancel_off_rejects_invalid_request_id():
    harness = make_deps(power_state=seeded_state())

    response = invoke(
        harness,
        make_power_event("/power/cancel-off", {"request_id": "nope"}),
    )

    assert response["statusCode"] == 400
    assert body_of(response) == {"ok": False, "error": "invalid_request_id"}
