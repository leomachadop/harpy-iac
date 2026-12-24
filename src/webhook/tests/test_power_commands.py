"""Telegram power commands: /pcoff and /pccancel."""

from __future__ import annotations

import json
import logging
import uuid

import pytest

import handler
import tuya_client
from helpers import (
    TEST_CONTROL_QUEUE_URL,
    FakeAwsClientError,
    make_deps,
    make_event,
    make_update,
)


def invoke(harness, event):
    harness.use()
    return handler.lambda_handler(event, None)


def telegram_text(harness, index=-1):
    request = harness.urlopen.requests[index]
    return json.loads(request.data.decode("utf-8"))["text"]


def seeded_state(**overrides):
    state = {
        "active_request_id": "11111111-1111-4111-8111-111111111111",
        "status": "requested",
        "requested_at": 1_699_999_000,
        "cancelled_at": None,
        "updated_at": 1_699_999_000,
    }
    state.update(overrides)
    return state


@pytest.mark.parametrize("text", ["/pcoff", "/pccancel"])
def test_power_commands_are_rejected_for_non_admin(text):
    harness = make_deps(users={"222": "guest"})

    response = invoke(harness, make_event(make_update(text=text, from_id=222, chat_id=555)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    assert harness.ssm.put_calls == []
    assert telegram_text(harness) == handler.POWER_ADMIN_ONLY_MESSAGE


@pytest.mark.parametrize(
    "text",
    ["/pcoff", "/pcoff@harpy_leo_bot", "/PCOFF"],
)
def test_pcoff_enqueues_pc_off_directly_with_single_reply(text):
    harness = make_deps(users={"111": "admin"}, switch_state=True)

    response = invoke(harness, make_event(make_update(text=text, from_id=111, chat_id=555)))

    assert response["statusCode"] == 200
    assert harness.tuya.switch_calls == 1
    assert harness.tuya.ensure_calls == 0
    assert len(harness.sqs.sent) == 1
    sent = harness.sqs.sent[0]
    assert sent["QueueUrl"] == TEST_CONTROL_QUEUE_URL
    payload = json.loads(sent["MessageBody"])
    request_id = payload["request_id"]
    assert str(uuid.UUID(request_id)) == request_id
    assert request_id == harness.uuids[0]
    assert payload == {
        "v": 1,
        "action": "pc_off",
        "request_id": request_id,
        "requested_at": 1_700_000_000,
        "ttl_seconds": 60,
        "profile": "admin",
        "chat_id": 555,
        "chat_type": "private",
        "from_id": 111,
        "message_id": 789,
        "message_thread_id": None,
    }
    assert harness.ssm.state() == {
        "active_request_id": request_id,
        "status": "requested",
        "requested_at": 1_700_000_000,
        "cancelled_at": None,
        "updated_at": 1_700_000_000,
    }
    # Exactly one Telegram message: the immediate Lambda reply.
    assert len(harness.urlopen.requests) == 1
    assert telegram_text(harness) == handler.PC_OFF_SCHEDULED_MESSAGE


def test_pcoff_replies_already_off_when_switch_is_off_without_enqueue():
    harness = make_deps(users={"111": "admin"}, switch_state=False)

    response = invoke(harness, make_event(make_update(text="/pcoff", from_id=111, chat_id=555)))

    assert response["statusCode"] == 200
    assert harness.tuya.switch_calls == 1
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert harness.ssm.put_calls == []
    assert len(harness.urlopen.requests) == 1
    assert telegram_text(harness) == handler.PC_ALREADY_OFF_MESSAGE


def test_pcoff_tuya_failure_replies_error_without_enqueue(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        users={"111": "admin"},
        switch_error=tuya_client.TuyaError("tuya_http_error", status_code=502),
    )

    response = invoke(harness, make_event(make_update(text="/pcoff", from_id=111, chat_id=555)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.ssm.put_calls == []
    assert telegram_text(harness) == handler.PC_CHECK_FAILED_MESSAGE
    assert "action=tuya" in caplog.text
    assert "status_code=502" in caplog.text


@pytest.mark.parametrize("text", ["/pcoff now", "/pccancel now", "/pcoff@"])
def test_power_invalid_arguments_reply_usage_without_side_effects(text):
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(text=text, from_id=111, chat_id=555)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.switch_calls == 0
    assert harness.tuya.ensure_calls == 0
    assert telegram_text(harness) == handler.POWER_USAGE_MESSAGE


@pytest.mark.parametrize("previous_status", ["requested", "scheduled"])
def test_pcoff_marks_previous_pending_request_as_superseded(previous_status):
    previous_id = "11111111-1111-4111-8111-111111111111"
    harness = make_deps(
        users={"111": "admin"},
        power_state=seeded_state(
            active_request_id=previous_id,
            status=previous_status,
            cancelled_at=None,
        ),
    )

    response = invoke(harness, make_event(make_update(text="/pcoff", from_id=111)))

    assert response["statusCode"] == 200
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    new_id = payload["request_id"]
    assert new_id != previous_id
    state = harness.ssm.state()
    assert state["active_request_id"] == new_id
    assert state["status"] == "requested"
    assert state["superseded_request_ids"] == [previous_id]


def test_pcoff_does_not_supersede_completed_request():
    previous_id = "11111111-1111-4111-8111-111111111111"
    harness = make_deps(
        users={"111": "admin"},
        power_state=seeded_state(active_request_id=previous_id, status="completed"),
    )

    invoke(harness, make_event(make_update(text="/pcoff", from_id=111)))

    state = harness.ssm.state()
    assert state["status"] == "requested"
    assert "superseded_request_ids" not in state


def test_pcoff_sqs_failure_marks_state_cancelled_and_replies_failure():
    harness = make_deps(
        users={"111": "admin"},
        sqs_error=FakeAwsClientError("AccessDenied", 403),
    )

    response = invoke(harness, make_event(make_update(text="/pcoff", from_id=111)))

    assert response["statusCode"] == 200
    state = harness.ssm.state()
    assert state["active_request_id"] == harness.uuids[0]
    assert state["status"] == "cancelled"
    assert state["cancelled_at"] == 1_700_000_000
    assert telegram_text(harness) == handler.PC_OFF_FAILED_MESSAGE


def test_pcoff_state_write_failure_does_not_enqueue():
    harness = make_deps(
        users={"111": "admin"},
        power_write_failure=FakeAwsClientError("AccessDenied", 403),
    )

    response = invoke(harness, make_event(make_update(text="/pcoff", from_id=111)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert telegram_text(harness) == handler.PC_OFF_FAILED_MESSAGE


def test_pccancel_without_state_generates_control_uuid_and_enqueues_pc_cancel():
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(text="/pccancel", from_id=111, chat_id=555)))

    assert response["statusCode"] == 200
    control_uuid = harness.uuids[0]
    assert harness.ssm.state() == {
        "active_request_id": control_uuid,
        "status": "cancelled",
        "requested_at": None,
        "cancelled_at": 1_700_000_000,
        "updated_at": 1_700_000_000,
    }
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_CONTROL_QUEUE_URL
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload == {
        "v": 1,
        "action": "pc_cancel",
        "request_id": control_uuid,
        "requested_at": 1_700_000_000,
        "profile": "admin",
        "chat_id": 555,
        "chat_type": "private",
        "from_id": 111,
        "message_id": 789,
        "message_thread_id": None,
    }
    assert harness.tuya.switch_calls == 0
    assert harness.tuya.ensure_calls == 0
    assert telegram_text(harness) == handler.PC_CANCELLED_MESSAGE


def test_pccancel_uses_active_request_id_and_marks_state_cancelled():
    active_id = "22222222-2222-4222-8222-222222222222"
    harness = make_deps(
        users={"111": "admin"},
        power_state=seeded_state(active_request_id=active_id, status="scheduled"),
    )

    response = invoke(harness, make_event(make_update(text="/pccancel", from_id=111, chat_id=555)))

    assert response["statusCode"] == 200
    state = harness.ssm.state()
    assert state["active_request_id"] == active_id
    assert state["status"] == "cancelled"
    assert state["cancelled_at"] == 1_700_000_000
    assert state["updated_at"] == 1_700_000_000
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["action"] == "pc_cancel"
    assert payload["request_id"] == active_id
    assert "ttl_seconds" not in payload
    assert harness.tuya.switch_calls == 0
    assert telegram_text(harness) == handler.PC_CANCELLED_MESSAGE


def test_pccancel_is_idempotent_for_already_cancelled_state():
    active_id = "22222222-2222-4222-8222-222222222222"
    harness = make_deps(
        users={"111": "admin"},
        power_state=seeded_state(
            active_request_id=active_id,
            status="cancelled",
            cancelled_at=1_699_999_500,
        ),
    )

    invoke(harness, make_event(make_update(text="/pccancel", from_id=111)))

    state = harness.ssm.state()
    assert state["status"] == "cancelled"
    assert state["cancelled_at"] == 1_699_999_500
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["request_id"] == active_id


def test_pccancel_sqs_failure_replies_failure_but_persists_cancelled():
    active_id = "22222222-2222-4222-8222-222222222222"
    harness = make_deps(
        users={"111": "admin"},
        power_state=seeded_state(active_request_id=active_id, status="requested"),
        sqs_error=FakeAwsClientError("AccessDenied", 403),
    )

    invoke(harness, make_event(make_update(text="/pccancel", from_id=111)))

    assert harness.ssm.state()["status"] == "cancelled"
    assert telegram_text(harness) == handler.PC_CANCEL_FAILED_MESSAGE


def test_power_commands_with_caption_are_not_treated_as_commands():
    harness = make_deps(users={"111": "admin"}, already_on=True)
    update = make_update(
        text=None,
        from_id=111,
        message_overrides={
            "caption": "/pcoff",
            "photo": [{"file_id": "photo-1", "width": 10, "height": 10, "file_size": 100}],
        },
    )

    invoke(harness, make_event(update))

    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] != TEST_CONTROL_QUEUE_URL
    assert harness.ssm.put_calls == []


def test_pccancel_reply_is_distinct_from_pcoff():
    off = make_deps(users={"111": "admin"}, already_on=True)
    invoke(off, make_event(make_update(text="/pcoff", from_id=111, chat_id=555)))
    cancel = make_deps(users={"111": "admin"})
    invoke(cancel, make_event(make_update(text="/pccancel", from_id=111, chat_id=555)))

    off_text = telegram_text(off)
    cancel_text = telegram_text(cancel)
    assert off_text == handler.PC_OFF_SCHEDULED_MESSAGE
    assert cancel_text == handler.PC_CANCELLED_MESSAGE
    assert off_text != cancel_text
    assert off_text.startswith("SHUTTING DOWN the PC")
    assert "/pccancel" in off_text
    assert "CANCELLED" in cancel_text
    assert "stays on" in cancel_text
    assert "SHUTTING DOWN" not in cancel_text
