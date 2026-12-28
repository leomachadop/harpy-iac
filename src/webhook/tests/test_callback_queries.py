from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import handler
from helpers import (
    FakeResponse,
    ALLOWED_USERS_PARAM,
    GROUP_PROFILES_PARAM,
    TEST_QUEUE_URL,
    FakeAwsClientError,
    make_deps,
    make_event,
    make_update,
)

USERS = {"111": "admin", "222": "guest", "333": "casa", "444": "partner"}
GROUPS = {"-1001": "admin", "-1002": "casa"}


def callback_update(*, sender=111, chat_id=111, chat_type="private", thread_id=None):
    message = {
        "message_id": 789,
        # The message containing the buttons was sent by the bot.
        "from": {"id": 9000, "is_bot": True, "first_name": "Bot"},
        "chat": {"id": chat_id, "type": chat_type},
        "date": 1_700_000_000,
        "text": "Approve this draft?",
    }
    if thread_id is not None:
        message["message_thread_id"] = thread_id
        message["is_topic_message"] = True
    return {
        "update_id": 10,
        "callback_query": {
            "id": "callback-10",
            "from": {"id": sender, "is_bot": False, "first_name": "Tester"},
            "message": message,
            "chat_instance": "instance-1",
            "data": "mcb:0123456789ab",
        },
    }


def invoke(harness, update=None, **event_options):
    harness.use()
    if update is None:
        update = callback_update()
    return handler.lambda_handler(make_event(update, **event_options), None)


def deps(**kwargs):
    kwargs.setdefault("users", USERS)
    kwargs.setdefault("group_profiles", GROUPS)
    kwargs.setdefault("partner_chat_id", 555)
    return make_deps(**kwargs)


def assert_no_side_effects(harness):
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    assert harness.urlopen.requests == []


@pytest.mark.parametrize(
    "sender,chat_id,chat_type,thread_id,profile",
    [
        (111, 111, "private", None, "admin"),
        (222, 222, "private", None, "guest"),
        (555, 555, "private", None, "partner"),
        (111, 555, "private", None, "partner"),
        (111, -1001, "supergroup", 42, "admin"),
        (111, -1001, "supergroup", None, "admin"),
        (222, -1002, "group", None, "casa"),
        (333, -2000, "group", None, "casa"),
        (111, -2000, "supergroup", 7, "casa"),
    ],
)
def test_authorized_callback_is_forwarded(sender, chat_id, chat_type, thread_id, profile):
    harness = deps()
    update = callback_update(
        sender=sender, chat_id=chat_id, chat_type=chat_type, thread_id=thread_id
    )

    response = invoke(harness, update, is_base64=True)

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    sent = harness.sqs.sent[0]
    assert sent["QueueUrl"] == TEST_QUEUE_URL
    assert json.loads(sent["MessageBody"]) == {
        "v": 1,
        "profile": profile,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "from_id": sender,
        "message_id": 789,
        "message_thread_id": thread_id,
        "text": "",
        "raw_update": update,
        "callback_query": {
            "id": "callback-10",
            "data": "mcb:0123456789ab",
            "message_id": 789,
        },
    }
    assert harness.tuya.ensure_calls == 1


@pytest.mark.parametrize(
    "sender,chat_id,chat_type",
    [
        (999, 999, "private"),
        (999, -1001, "supergroup"),
        (999, -2000, "group"),
        (222, -1001, "supergroup"),
        (333, -1001, "supergroup"),
        (444, -1001, "supergroup"),
    ],
)
def test_unauthorized_callback_is_ignored(sender, chat_id, chat_type):
    harness = deps()
    update = callback_update(
        sender=sender, chat_id=chat_id, chat_type=chat_type,
        thread_id=42 if chat_type == "supergroup" else None,
    )
    # An authorized author of the original message must not authorize the clicker.
    update["callback_query"]["message"]["from"] = {"id": 111}

    assert invoke(harness, update)["statusCode"] == 200
    assert_no_side_effects(harness)


@pytest.mark.parametrize(
    "path,value",
    [
        (("callback_query",), None),
        (("callback_query",), []),
        (("callback_query", "id"), None),
        (("callback_query", "id"), 123),
        (("callback_query", "id"), " "),
        (("callback_query", "id"), "\ud800"),
        (("callback_query", "data"), None),
        (("callback_query", "data"), ""),
        (("callback_query", "data"), "  "),
        (("callback_query", "data"), 42),
        (("callback_query", "data"), "x" * 65),
        (("callback_query", "data"), "é" * 33),
        (("callback_query", "data"), "\ud800"),
        (("callback_query", "from"), None),
        (("callback_query", "from"), "111"),
        (("callback_query", "from", "id"), None),
        (("callback_query", "from", "id"), "111"),
        (("callback_query", "from", "id"), True),
        (("callback_query", "from", "id"), -1),
        (("callback_query", "message"), None),
        (("callback_query", "message"), []),
        (("callback_query", "message", "message_id"), None),
        (("callback_query", "message", "message_id"), 0),
        (("callback_query", "message", "message_id"), True),
        (("callback_query", "message", "message_id"), "789"),
        (("callback_query", "message", "chat"), None),
        (("callback_query", "message", "chat", "id"), "111"),
        (("callback_query", "message", "chat", "id"), True),
        (("callback_query", "message", "chat", "type"), None),
        (("callback_query", "message", "chat", "type"), []),
        (("callback_query", "message", "chat", "type"), "channel"),
        (("callback_query", "message", "message_thread_id"), 0),
        (("callback_query", "message", "message_thread_id"), "42"),
        (("callback_query", "message", "message_thread_id"), False),
        (("callback_query", "inline_message_id"), "inline-1"),
    ],
)
def test_malformed_callback_is_ignored(path, value):
    harness = deps()
    update = callback_update()
    target = update
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    assert invoke(harness, update)["statusCode"] == 200
    assert_no_side_effects(harness)


def test_inline_mode_callback_without_message_is_ignored():
    harness = deps()
    update = callback_update()
    del update["callback_query"]["message"]
    update["callback_query"]["inline_message_id"] = "inline-1"

    assert invoke(harness, update)["statusCode"] == 200
    assert_no_side_effects(harness)


def test_ambiguous_update_is_ignored():
    harness = deps()
    update = callback_update()
    update["message"] = make_update(text="/stop")["message"]

    assert invoke(harness, update)["statusCode"] == 200
    assert_no_side_effects(harness)


@pytest.mark.parametrize("secret", [None, "wrong-secret"])
def test_callback_requires_webhook_secret(secret):
    harness = deps()
    assert invoke(harness, secret=secret)["statusCode"] == 403
    assert_no_side_effects(harness)


@pytest.mark.parametrize(
    "options",
    [
        {"users_raw": "not-json"},
        {"users": {"111": "unknown-profile"}},
        {"ssm_failures": {ALLOWED_USERS_PARAM: FakeAwsClientError("InternalError", 500)}},
    ],
)
def test_callback_fails_closed_when_allowlist_is_invalid_or_unavailable(options):
    harness = deps(**options)
    assert invoke(harness)["statusCode"] == 200
    assert_no_side_effects(harness)


def test_group_callback_fails_closed_when_group_mapping_is_invalid():
    harness = deps(group_profiles_raw="not-json")
    update = callback_update(chat_id=-1001, chat_type="supergroup", thread_id=42)
    assert invoke(harness, update)["statusCode"] == 200
    assert_no_side_effects(harness)


def test_group_mapping_storage_failure_drops_callback():
    harness = deps(
        ssm_failures={GROUP_PROFILES_PARAM: FakeAwsClientError("InternalError", 500)}
    )
    update = callback_update(chat_id=-1001, chat_type="supergroup")
    assert invoke(harness, update)["statusCode"] == 200
    assert_no_side_effects(harness)


def test_callback_wakes_pc_in_same_topic():
    harness = deps(already_on=False)
    harness.urlopen.responses = [FakeResponse(200, b'{"ok": true}')]
    update = callback_update(chat_id=-1001, chat_type="supergroup", thread_id=42)

    assert invoke(harness, update)["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.tuya.ensure_calls == 1
    assert len(harness.urlopen.requests) == 1
    notice = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert notice["chat_id"] == -1001
    assert notice["message_thread_id"] == 42


def test_callback_is_queued_when_power_check_fails():
    harness = deps(tuya_error=RuntimeError("power unavailable"))
    assert invoke(harness)["statusCode"] == 200
    assert len(harness.sqs.sent) == 1


def test_callback_data_is_never_treated_as_a_command():
    harness = deps()
    update = callback_update()
    update["callback_query"]["data"] = "/stop"
    assert invoke(harness, update)["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_QUEUE_URL
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["text"] == ""
    assert payload["callback_query"]["data"] == "/stop"


def test_callback_queue_failure_does_not_log_payload(caplog):
    harness = deps(sqs_error=RuntimeError("mcb:0123456789ab"))
    caplog.set_level("INFO")
    assert invoke(harness)["statusCode"] == 200
    assert harness.sqs.sent == []
    assert "sqs_send_message" in caplog.text
    assert "mcb:0123456789ab" not in caplog.text
    assert "callback-10" not in caplog.text


def test_normal_message_payload_is_unchanged():
    harness = deps()
    update = make_update(
        text="hello", from_id=111, chat_id=-1001, chat_type="supergroup",
        message_overrides={"message_thread_id": 42},
    )
    original = copy.deepcopy(update)
    assert invoke(harness, update)["statusCode"] == 200
    assert json.loads(harness.sqs.sent[0]["MessageBody"]) == {
        "v": 1,
        "profile": "admin",
        "chat_id": -1001,
        "chat_type": "supergroup",
        "from_id": 111,
        "message_id": 789,
        "message_thread_id": 42,
        "text": "hello",
        "raw_update": original,
    }


@pytest.mark.parametrize("name", ["README.md", "AGENTS.md"])
def test_documented_webhook_subscribes_to_messages_and_callbacks(name):
    root = Path(__file__).resolve().parents[3]
    content = (root / name).read_text(encoding="utf-8")
    lines = [line for line in content.splitlines() if "secret_token" in line and "allowed_updates" in line]
    assert len(lines) == 1
    assert 'allowed_updates' in lines[0]
    normalized = lines[0].replace('\\"', '"')
    fragment = normalized.split('"allowed_updates":', 1)[1].split("]", 1)[0] + "]"
    assert json.loads(fragment) == ["message", "callback_query"]
