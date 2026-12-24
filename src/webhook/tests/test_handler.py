import uuid
import json
import logging
import urllib.error

import pytest

import handler
import tuya_client
from helpers import (
    ALLOWED_USERS_PARAM,
    GROUP_PROFILES_PARAM,
    POWER_API_TOKEN_PARAM,
    POWER_STATE_PARAM,
    TEST_BOT_TOKEN,
    TEST_CONTROL_QUEUE_URL,
    TEST_QUEUE_URL,
    TEST_WEBHOOK_SECRET,
    WEBHOOK_SECRET_PARAM,
    FakeAwsClientError,
    FakeResponse,
    FakeSqsClient,
    FakeSsmClient,
    FakeUrlOpen,
    make_deps,
    make_event,
    make_update,
)

SENSITIVE_TEXT = "private-message-text-42"


def invoke(harness, event):
    harness.use()
    return handler.lambda_handler(event, None)


def body_of(response):
    return json.loads(response["body"])


# --- Happy path and payload ---


def test_valid_private_user_enqueues_versioned_payload():
    harness = make_deps()
    update = make_update(text="good morning", from_id=111, chat_id=555, chat_type="private", message_id=42)

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert len(harness.sqs.sent) == 1
    sent = harness.sqs.sent[0]
    assert sent["QueueUrl"] == TEST_QUEUE_URL
    assert json.loads(sent["MessageBody"]) == {
        "v": 1,
        "profile": "admin",
        "chat_id": 555,
        "chat_type": "private",
        "from_id": 111,
        "message_id": 42,
        "message_thread_id": None,
        "text": "good morning",
        "raw_update": update,
    }


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
def test_group_and_supergroup_messages_use_casa_profile(chat_type):
    harness = make_deps(users={"111": "guest"})
    update = make_update(chat_type=chat_type, chat_id=-100123, from_id=111, text="turn pc on")

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["profile"] == "casa"
    assert payload["chat_type"] == chat_type
    assert payload["chat_id"] == -100123


def test_private_user_with_casa_profile_keeps_casa():
    harness = make_deps(users={"111": "casa"})

    invoke(harness, make_event(make_update(chat_type="private", text="hi")))

    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["profile"] == "casa"


def test_partner_private_chat_routes_to_partner_profile():
    harness = make_deps(users={"111": "admin"}, partner_chat_id=555)
    update = make_update(
        text="good evening",
        from_id=555,
        chat_id=555,
        chat_type="private",
        message_id=77,
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert len(harness.sqs.sent) == 1
    assert json.loads(harness.sqs.sent[0]["MessageBody"]) == {
        "v": 1,
        "profile": "partner",
        "chat_id": 555,
        "chat_type": "private",
        "from_id": 555,
        "message_id": 77,
        "message_thread_id": None,
        "text": "good evening",
        "raw_update": update,
    }


def test_partner_private_chat_with_allowlisted_profile_routes_to_partner():
    harness = make_deps(users={"111": "admin", "555": "guest"}, partner_chat_id=555)

    invoke(harness, make_event(make_update(from_id=555, chat_id=555, chat_type="private")))

    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["profile"] == "partner"
    assert payload["chat_id"] == 555
    assert payload["from_id"] == 555


def test_partner_config_does_not_change_admin_private_chat():
    harness = make_deps(users={"111": "admin"}, partner_chat_id=555)

    invoke(harness, make_event(make_update(from_id=111, chat_id=111, chat_type="private")))

    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["profile"] == "admin"


def test_unknown_private_chat_is_ignored_when_partner_is_configured():
    harness = make_deps(users={"111": "admin"}, partner_chat_id=555)

    response = invoke(harness, make_event(make_update(from_id=999, chat_id=999, text=SENSITIVE_TEXT)))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []


def test_partner_chat_id_in_group_still_routes_to_casa():
    harness = make_deps(users={"555": "partner"}, partner_chat_id=-100555)

    invoke(harness, make_event(make_update(chat_id=-100555, from_id=555, chat_type="group")))

    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["profile"] == "casa"
    assert payload["chat_type"] == "group"


def test_unknown_user_is_ignored_silently():
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(from_id=999, text=SENSITIVE_TEXT)))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []


# --- Forum topics (message_thread_id) ---


def test_forum_topic_message_enqueues_message_thread_id():
    harness = make_deps(users={"111": "guest"})
    update = make_update(
        chat_type="supergroup",
        chat_id=-100123,
        from_id=111,
        text="resumo da agenda",
        message_overrides={"message_thread_id": 42, "is_topic_message": True},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["v"] == 1
    assert payload["profile"] == "casa"
    assert payload["chat_id"] == -100123
    assert payload["chat_type"] == "supergroup"
    assert payload["from_id"] == 111
    assert payload["message_thread_id"] == 42
    assert payload["raw_update"] == update


@pytest.mark.parametrize("thread_id", [0, -1, "42", True, False, 1.5, [], {}])
def test_invalid_message_thread_id_is_ignored_as_malformed(thread_id):
    harness = make_deps(users={"111": "guest"})
    update = make_update(
        chat_type="supergroup",
        chat_id=-100123,
        from_id=111,
        text=SENSITIVE_TEXT,
        message_overrides={"message_thread_id": thread_id},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []


def test_mapped_supergroup_routes_to_admin_profile():
    harness = make_deps(
        users={"111": "admin", "222": "guest"},
        group_profiles={"-100999": "admin"},
    )
    update = make_update(
        chat_type="supergroup",
        chat_id=-100999,
        from_id=111,
        text="meu topico pessoal",
        message_overrides={"message_thread_id": 42, "is_topic_message": True},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["profile"] == "admin"
    assert payload["chat_type"] == "supergroup"
    assert payload["chat_id"] == -100999
    assert payload["from_id"] == 111
    assert payload["message_thread_id"] == 42


def test_mapped_supergroup_ignores_sender_with_other_profile():
    harness = make_deps(
        users={"111": "admin", "222": "guest"},
        group_profiles={"-100999": "admin"},
    )
    update = make_update(
        chat_type="supergroup",
        chat_id=-100999,
        from_id=222,
        text=SENSITIVE_TEXT,
        message_overrides={"message_thread_id": 42},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []


def test_unmapped_supergroup_keeps_casa_even_with_group_profiles_configured():
    harness = make_deps(
        users={"111": "admin"},
        group_profiles={"-100999": "admin"},
    )
    update = make_update(chat_type="supergroup", chat_id=-100111, from_id=111, text="oi")

    invoke(harness, make_event(update))

    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["profile"] == "casa"
    assert payload["message_thread_id"] is None


def test_group_profiles_ssm_failure_returns_200_without_side_effects(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        users={"111": "admin"},
        group_profiles={"-100999": "admin"},
        ssm_failures={
            GROUP_PROFILES_PARAM: FakeAwsClientError("ThrottlingException", 400)
        },
    )
    update = make_update(
        chat_type="supergroup",
        chat_id=-100999,
        from_id=111,
        text=SENSITIVE_TEXT,
        message_overrides={"message_thread_id": 42},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert "action=load_allowed_users" in caplog.text
    assert "status_code=400" in caplog.text
    assert str(-100999) not in caplog.text
    assert SENSITIVE_TEXT not in caplog.text


def test_pc_off_power_on_notice_is_sent_in_the_message_thread():
    harness = make_deps(users={"111": "admin"}, already_on=False)
    update = make_update(
        chat_type="supergroup",
        chat_id=-100999,
        from_id=111,
        text="liga o pc",
        message_overrides={"message_thread_id": 77},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    telegram_payload = json.loads(
        harness.urlopen.requests[0].data.decode("utf-8")
    )
    assert telegram_payload["chat_id"] == -100999
    assert telegram_payload["message_thread_id"] == 77
    assert len(harness.sqs.sent) == 1


# --- Origin validation ---


def test_invalid_secret_returns_403_without_side_effects(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps()

    response = invoke(harness, make_event(make_update(), secret="wrong-secret"))

    assert response["statusCode"] == 403
    assert body_of(response) == {"ok": False}
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []
    assert "webhook_secret_rejected" in caplog.text
    assert "wrong-secret" not in caplog.text
    assert TEST_WEBHOOK_SECRET not in caplog.text


def test_missing_secret_header_returns_403():
    harness = make_deps()

    response = invoke(harness, make_event(make_update(), secret=None))

    assert response["statusCode"] == 403
    assert harness.sqs.sent == []


def test_non_ascii_secret_header_returns_403():
    harness = make_deps()

    response = invoke(harness, make_event(make_update(), secret="non-ascii-secret-ç"))

    assert response["statusCode"] == 403
    assert harness.sqs.sent == []


def test_secret_header_lookup_is_case_insensitive():
    harness = make_deps()
    event = make_event(
        make_update(),
        headers={"X-Telegram-Bot-Api-Secret-Token": TEST_WEBHOOK_SECRET},
    )

    response = invoke(harness, event)

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1


# --- HTTP method and body parsing ---


@pytest.mark.parametrize("method", ["GET", "PUT", "OPTIONS"])
def test_non_post_requests_return_200_without_side_effects(method):
    harness = make_deps()

    response = invoke(harness, make_event(make_update(), method=method, secret=None))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.ssm.calls == []
    assert harness.sqs.sent == []


def test_invalid_json_body_returns_200_without_side_effects():
    harness = make_deps()

    response = invoke(harness, make_event(raw_body="{not-json"))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0


def test_empty_body_returns_200_without_side_effects():
    harness = make_deps()

    response = invoke(harness, make_event(raw_body=""))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []


def test_json_array_body_returns_200_without_side_effects():
    harness = make_deps()

    response = invoke(harness, make_event(raw_body="[]"))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []


def test_base64_encoded_body_is_processed():
    harness = make_deps()

    response = invoke(harness, make_event(make_update(text="hi"), is_base64=True))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1


def test_invalid_base64_body_returns_200_without_side_effects():
    harness = make_deps()

    response = invoke(harness, make_event(raw_body="!!!not-base64!!!", is_base64=True))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []


# --- Message filter ---


@pytest.mark.parametrize(
    "update",
    [
        pytest.param(
            make_update(text=None, message_overrides={"sticker": {"file_id": "st"}}),
            id="sticker",
        ),
        pytest.param(
            make_update(text=None, message_overrides={"document": {"file_id": "doc"}}),
            id="document_without_mime",
        ),
        pytest.param(
            make_update(
                text=None,
                message_overrides={
                    "document": {
                        "file_id": "doc",
                        "file_name": "archive.zip",
                        "mime_type": "application/zip",
                    }
                },
            ),
            id="document_not_supported",
        ),
        pytest.param(
            make_update(text=None, message_overrides={"photo": []}),
            id="empty_photo_array",
        ),
        pytest.param(
            make_update(text=None, message_overrides={"photo": [{"width": 100}]}),
            id="photo without file_id",
        ),
        pytest.param(
            {"update_id": 2, "edited_message": make_update()["message"]},
            id="edited_message",
        ),
        pytest.param(
            {"update_id": 3, "callback_query": {"id": "cb", "from": {"id": 111}, "data": "x"}},
            id="callback_query",
        ),
        pytest.param(
            {
                "update_id": 4,
                "channel_post": {
                    "message_id": 1,
                    "chat": {"id": -100, "type": "channel"},
                    "text": "hi",
                },
            },
            id="channel_post",
        ),
        pytest.param(
            {"update_id": 5, "my_chat_member": {"chat": {"id": 999, "type": "private"}}},
            id="my_chat_member",
        ),
    ],
)
def test_updates_without_message_text_are_ignored(update):
    harness = make_deps()

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []


def test_photo_picks_largest_size_and_uses_caption_as_text():
    harness = make_deps()
    photo = [
        {"file_id": "small", "file_unique_id": "u1", "width": 90, "height": 90, "file_size": 900},
        {"file_id": "large", "file_unique_id": "u2", "width": 1280, "height": 960, "file_size": 190000},
    ]
    update = make_update(text=None, message_overrides={"photo": photo, "caption": "legenda da foto"})

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["text"] == "legenda da foto"
    assert payload["attachments"] == [
        {
            "kind": "photo",
            "file_id": "large",
            "file_unique_id": "u2",
            "width": 1280,
            "height": 960,
            "file_size": 190000,
        }
    ]


def test_photo_without_caption_is_enqueued_with_empty_text():
    harness = make_deps()
    update = make_update(
        text=None,
        message_overrides={"photo": [{"file_id": "only", "width": 800, "height": 600}]},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["text"] == ""
    assert payload["attachments"] == [
        {"kind": "photo", "file_id": "only", "width": 800, "height": 600}
    ]


def test_image_document_is_enqueued_with_metadata():
    harness = make_deps()
    document = {
        "file_id": "doc-1",
        "file_unique_id": "uniq-1",
        "file_name": "IMG_0001.JPG",
        "mime_type": "image/jpeg",
        "file_size": 1234567,
    }
    update = make_update(
        text=None, message_overrides={"document": document, "caption": "sem compressão"}
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["text"] == "sem compressão"
    assert payload["attachments"] == [
        {
            "kind": "document",
            "file_id": "doc-1",
            "mime_type": "image/jpeg",
            "file_unique_id": "uniq-1",
            "file_name": "IMG_0001.JPG",
            "file_size": 1234567,
            "category": "image",
            "extension": ".jpg",
        }
    ]


def test_plain_text_payload_has_no_attachments_key():
    harness = make_deps()

    invoke(harness, make_event(make_update(text="só texto")))

    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert "attachments" not in payload


@pytest.mark.parametrize(
    "update",
    [
        pytest.param(make_update(from_field_present=False), id="missing_from"),
        pytest.param(make_update(from_id="111"), id="from_id_as_string"),
        pytest.param(make_update(from_id=True), id="from_id_as_bool"),
        pytest.param(make_update(message_id="789"), id="message_id_as_string"),
        pytest.param(
            {"update_id": 1, "message": {"from": {"id": 111}, "text": "hi", "chat": {"id": 1, "type": "private"}}},
            id="missing_message_id",
        ),
        pytest.param(
            {"update_id": 1, "message": {"message_id": 1, "from": {"id": 111}, "text": "hi"}},
            id="missing_chat",
        ),
        pytest.param(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "from": {"id": 111},
                    "text": "hi",
                    "chat": {"id": 1},
                },
            },
            id="missing_chat_type",
        ),
    ],
)
def test_malformed_messages_are_ignored(update):
    harness = make_deps()

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []


# --- Tuya / Telegram notice ---


def test_pc_off_turns_on_notifies_telegram_and_enqueues():
    harness = make_deps(already_on=False)

    response = invoke(harness, make_event(make_update(chat_id=555, text="turn on")))

    assert response["statusCode"] == 200
    assert harness.tuya.ensure_calls == 1
    assert len(harness.urlopen.requests) == 1

    telegram_request = harness.urlopen.requests[0]
    assert telegram_request.full_url == f"https://api.telegram.org/bot{TEST_BOT_TOKEN}/sendMessage"
    assert telegram_request.get_method() == "POST"
    telegram_payload = json.loads(telegram_request.data.decode("utf-8"))
    assert telegram_payload["chat_id"] == 555
    assert "message_thread_id" not in telegram_payload
    assert "30" in telegram_payload["text"]
    assert len(harness.sqs.sent) == 1


def test_pc_on_does_not_notify_telegram_but_enqueues():
    harness = make_deps(already_on=True)

    response = invoke(harness, make_event(make_update(chat_id=555, text="turn on")))

    assert response["statusCode"] == 200
    assert harness.tuya.ensure_calls == 1
    assert harness.urlopen.requests == []
    assert len(harness.sqs.sent) == 1


def test_tuya_failure_logs_only_type_and_status_and_still_enqueues(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        tuya_error=tuya_client.TuyaError("tuya_http_error", status_code=502)
    )

    response = invoke(harness, make_event(make_update(text=SENSITIVE_TEXT)))

    assert response["statusCode"] == 200
    assert harness.urlopen.requests == []
    assert len(harness.sqs.sent) == 1
    assert "action=tuya" in caplog.text
    assert "exception_type=TuyaError" in caplog.text
    assert "status_code=502" in caplog.text
    assert "tuya_http_error" not in caplog.text
    assert SENSITIVE_TEXT not in caplog.text
    assert TEST_BOT_TOKEN not in caplog.text
    assert TEST_WEBHOOK_SECRET not in caplog.text


def test_telegram_failure_logs_only_type_and_status_and_still_enqueues(caplog):
    caplog.set_level(logging.DEBUG)
    telegram_url = f"https://api.telegram.org/bot{TEST_BOT_TOKEN}/sendMessage"
    urlopen = FakeUrlOpen(
        [urllib.error.HTTPError(telegram_url, 429, "Too Many Requests", {}, None)]
    )
    harness = make_deps(already_on=False, urlopen=urlopen)

    response = invoke(harness, make_event(make_update(text=SENSITIVE_TEXT)))

    assert response["statusCode"] == 200
    assert len(harness.urlopen.requests) == 1
    assert len(harness.sqs.sent) == 1
    assert "action=telegram_send_message" in caplog.text
    assert "exception_type=TelegramError" in caplog.text
    assert "status_code=429" in caplog.text
    assert "telegram_http_error" not in caplog.text
    assert TEST_BOT_TOKEN not in caplog.text
    assert SENSITIVE_TEXT not in caplog.text


def test_telegram_unexpected_status_still_enqueues_and_returns_200(caplog):
    caplog.set_level(logging.DEBUG)
    urlopen = FakeUrlOpen([FakeResponse(500, b"{}")])
    harness = make_deps(already_on=False, urlopen=urlopen)

    response = invoke(harness, make_event(make_update(text="hi")))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert "exception_type=TelegramError" in caplog.text
    assert "status_code=500" in caplog.text


# --- SSM and SQS failures ---


def test_sqs_failure_returns_200_and_logs_only_type_and_status(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(sqs_error=FakeAwsClientError("AccessDenied", 403))

    response = invoke(harness, make_event(make_update(text=SENSITIVE_TEXT)))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.sqs.sent == []
    assert "action=sqs_send_message" in caplog.text
    assert "exception_type=FakeAwsClientError" in caplog.text
    assert "status_code=403" in caplog.text
    assert "fake aws error" not in caplog.text
    assert SENSITIVE_TEXT not in caplog.text


def test_ssm_users_failure_returns_200_without_side_effects(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        ssm_failures={ALLOWED_USERS_PARAM: FakeAwsClientError("ThrottlingException", 400)}
    )

    response = invoke(harness, make_event(make_update(text=SENSITIVE_TEXT)))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.tuya.ensure_calls == 0
    assert harness.urlopen.requests == []
    assert harness.sqs.sent == []
    assert "action=load_allowed_users" in caplog.text
    assert "exception_type=FakeAwsClientError" in caplog.text
    assert "status_code=400" in caplog.text
    assert SENSITIVE_TEXT not in caplog.text


def test_ssm_secret_failure_returns_200_without_side_effects(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        ssm_failures={WEBHOOK_SECRET_PARAM: FakeAwsClientError("InternalServerError", 500)}
    )

    response = invoke(harness, make_event(make_update(text=SENSITIVE_TEXT)))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert harness.tuya.ensure_calls == 0
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []
    assert "action=load_webhook_secret" in caplog.text
    assert "exception_type=FakeAwsClientError" in caplog.text
    assert "status_code=500" in caplog.text
    assert TEST_WEBHOOK_SECRET not in caplog.text


def test_dependency_build_failure_returns_200(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)

    def explode(_service):
        raise RuntimeError("no aws credentials available")

    monkeypatch.setattr(handler.boto3, "client", explode)

    response = handler.lambda_handler(make_event(make_update(text=SENSITIVE_TEXT)), None)

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert "action=unhandled" in caplog.text
    assert "exception_type=RuntimeError" in caplog.text
    assert "no aws credentials available" not in caplog.text
    assert SENSITIVE_TEXT not in caplog.text


# --- Privacy and cache ---


def test_logs_never_contain_message_text_tokens_or_secrets(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(already_on=False)

    response = invoke(harness, make_event(make_update(text=SENSITIVE_TEXT)))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert SENSITIVE_TEXT not in caplog.text
    assert TEST_BOT_TOKEN not in caplog.text
    assert TEST_WEBHOOK_SECRET not in caplog.text
    for record in caplog.records:
        assert record.exc_info is None
        assert record.exc_text is None


def test_ssm_parameters_are_cached_between_invocations():
    harness = make_deps()

    invoke(harness, make_event(make_update()))
    invoke(harness, make_event(make_update()))

    assert sum(1 for call in harness.ssm.calls if call["Name"] == ALLOWED_USERS_PARAM) == 1
    assert sum(1 for call in harness.ssm.calls if call["Name"] == WEBHOOK_SECRET_PARAM) == 1
    assert len(harness.sqs.sent) == 2


def test_allowlist_changes_are_picked_up_after_ttl():
    harness = make_deps(users={"111": "admin"})
    harness.use()

    first = handler.lambda_handler(make_event(make_update(from_id=111)), None)
    assert first["statusCode"] == 200
    assert len(harness.sqs.sent) == 1

    # Remove the user from the allowlist; after 60s the cache expires and the user is ignored.
    harness.ssm.parameters[ALLOWED_USERS_PARAM] = json.dumps({"222": "guest"})
    response = handler.lambda_handler(make_event(make_update(from_id=111)), None)
    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 2  # still cached

    harness.clock.advance(60)
    response = handler.lambda_handler(make_event(make_update(from_id=111)), None)
    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 2  # now ignored

    response = handler.lambda_handler(make_event(make_update(from_id=222)), None)
    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 3


# --- Stop command (/stop, /cancel) -> global stop_all ---


def test_stop_command_enqueues_stop_all_without_tuya_and_acknowledges():
    harness = make_deps(
        users={"111": "admin"},
        group_profiles={"-100999": "admin"},
    )
    update = make_update(
        chat_type="supergroup",
        chat_id=-100999,
        from_id=111,
        text="/stop",
        message_id=321,
        message_overrides={"message_thread_id": 77},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert body_of(response) == {"ok": True}
    assert len(harness.sqs.sent) == 1
    sent = harness.sqs.sent[0]
    assert sent["QueueUrl"] == TEST_CONTROL_QUEUE_URL
    payload = json.loads(sent["MessageBody"])
    request_id = payload["request_id"]
    assert str(uuid.UUID(request_id)) == request_id
    assert payload == {
        "v": 1,
        "action": "stop_all",
        "request_id": request_id,
        "requested_at": 1_700_000_000,
        "profile": "admin",
        "chat_id": -100999,
        "chat_type": "supergroup",
        "from_id": 111,
        "message_id": 321,
        "message_thread_id": 77,
    }
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    assert len(harness.urlopen.requests) == 1
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["chat_id"] == -100999
    assert telegram_payload["message_thread_id"] == 77
    assert telegram_payload["text"] == handler.STOP_ALL_REQUESTED_MESSAGE


@pytest.mark.parametrize(
    "text",
    ["/stop@harpy_leo_bot", "/cancel", "/cancel@harpy_leo_bot", "  /STOP  "],
)
def test_stop_command_mention_alias_and_case_are_recognized(text):
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(text=text, from_id=111, chat_id=555)))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_CONTROL_QUEUE_URL
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["action"] == "stop_all"
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0


def test_stop_all_is_alias_for_stop_all_action():
    harness = make_deps(users={"111": "admin"})

    response = invoke(
        harness, make_event(make_update(text="/stop all", from_id=111, chat_id=555))
    )

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["action"] == "stop_all"
    assert payload["profile"] == "admin"
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["text"] == handler.STOP_ALL_REQUESTED_MESSAGE
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0


@pytest.mark.parametrize("text", ["/stop", "/stop all", "/cancel", "/cancel all"])
def test_stop_commands_are_rejected_for_non_admin_profile(text, caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(users={"222": "guest"})

    response = invoke(harness, make_event(make_update(text=text, from_id=222, chat_id=555)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["text"] == handler.STOP_ALL_REJECTED_MESSAGE
    assert "stop_command outcome=rejected reason=not_admin" in caplog.text
    assert "555" not in caplog.text


def test_stop_invalid_arguments_replies_with_usage_without_enqueue():
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(text="/stop now", from_id=111)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["text"] == handler.STOP_USAGE_MESSAGE


def test_stop_never_touches_tuya_even_when_switch_read_fails():
    harness = make_deps(
        users={"111": "admin"},
        switch_error=tuya_client.TuyaError("tuya_http_error", status_code=502),
    )

    response = invoke(harness, make_event(make_update(text="/stop", from_id=111)))

    assert response["statusCode"] == 200
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_CONTROL_QUEUE_URL


def test_stop_command_control_queue_failure_returns_200_and_replies_failure(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        users={"111": "admin"},
        sqs_error=FakeAwsClientError("AccessDenied", 403),
    )

    response = invoke(harness, make_event(make_update(text="/stop", from_id=111)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["text"] == handler.STOP_FAILED_MESSAGE
    assert "action=sqs_send_control" in caplog.text
    assert "exception_type=FakeAwsClientError" in caplog.text
    assert "status_code=403" in caplog.text
    assert "fake aws error" not in caplog.text


def test_stop_command_ack_failure_still_enqueues_and_returns_200(caplog):
    caplog.set_level(logging.DEBUG)
    telegram_url = f"https://api.telegram.org/bot{TEST_BOT_TOKEN}/sendMessage"
    urlopen = FakeUrlOpen(
        [urllib.error.HTTPError(telegram_url, 429, "Too Many Requests", {}, None)]
    )
    harness = make_deps(users={"111": "admin"}, urlopen=urlopen)

    response = invoke(harness, make_event(make_update(text="/stop", from_id=111)))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_CONTROL_QUEUE_URL
    assert "action=telegram_send_message" in caplog.text
    assert "exception_type=TelegramError" in caplog.text
    assert "status_code=429" in caplog.text
    assert TEST_BOT_TOKEN not in caplog.text


def test_stop_command_from_unauthorized_user_is_ignored():
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(text="/stop", from_id=999)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0


def test_stop_caption_with_photo_is_not_treated_as_a_command():
    harness = make_deps(users={"111": "admin"})
    update = make_update(
        text=None,
        from_id=111,
        message_overrides={
            "caption": "/stop",
            "photo": [{"file_id": "photo-1", "width": 10, "height": 10, "file_size": 100}],
        },
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_QUEUE_URL
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["text"] == "/stop"
    assert payload["attachments"][0]["file_id"] == "photo-1"
    assert harness.tuya.ensure_calls == 1


@pytest.mark.parametrize("text", ["/stopwatch", "please /stop", "/helpful"])
def test_non_stop_slash_text_keeps_normal_enqueue(text):
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(text=text, from_id=111)))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_QUEUE_URL
    assert json.loads(harness.sqs.sent[0]["MessageBody"])["text"] == text
    assert harness.tuya.ensure_calls == 1


# --- Help command (/help, /ajuda, /start) -> direct reply ---


def _telegram_reply(harness, index=-1):
    request = harness.urlopen.requests[index]
    return json.loads(request.data.decode("utf-8"))


@pytest.mark.parametrize(
    "text",
    ["/help", "/ajuda", "/start", "/help@harpy_leo_bot", "  /HELP  "],
)
def test_help_replies_directly_without_enqueue_or_tuya(text):
    harness = make_deps(users={"111": "admin"}, group_profiles={"-100999": "admin"})

    response = invoke(
        harness,
        make_event(
            make_update(
                text=text,
                from_id=111,
                chat_id=-100999,
                chat_type="supergroup",
                message_overrides={"message_thread_id": 77},
            )
        ),
    )

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    assert len(harness.urlopen.requests) == 1
    reply = _telegram_reply(harness)
    assert reply["text"] == handler.HELP_ADMIN_MESSAGE
    assert reply["message_thread_id"] == 77
    for command in ("/help", "/stop", "/pcoff", "/pccancel"):
        assert command in reply["text"]
    for command in ("/new", "/reset", "/compact"):
        assert command not in reply["text"]


@pytest.mark.parametrize(
    ("users", "from_id", "chat_id", "chat_type", "group_profiles"),
    [
        ({"222": "guest"}, 222, 555, "private", None),
        ({"333": "casa"}, 333, 556, "private", None),
        ({"222": "guest"}, 222, -100888, "supergroup", None),
    ],
)
def test_help_for_non_admin_profile_uses_user_text(
    users, from_id, chat_id, chat_type, group_profiles
):
    harness = make_deps(users=users, group_profiles=group_profiles)

    response = invoke(
        harness,
        make_event(
            make_update(text="/help", from_id=from_id, chat_id=chat_id, chat_type=chat_type)
        ),
    )

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    reply = _telegram_reply(harness)
    assert reply["text"] == handler.HELP_USER_MESSAGE
    assert "/help" in reply["text"]
    for command in ("/stop", "/pcoff", "/pccancel", "/new", "/reset", "/compact"):
        assert command not in reply["text"]


def test_help_partner_profile_uses_user_text():
    harness = make_deps(users={"111": "admin"}, partner_chat_id=444)

    response = invoke(
        harness, make_event(make_update(text="/help", from_id=444, chat_id=444))
    )

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert _telegram_reply(harness)["text"] == handler.HELP_USER_MESSAGE


def test_help_caption_keeps_normal_enqueue():
    harness = make_deps(users={"111": "admin"})
    update = make_update(
        text=None,
        from_id=111,
        message_overrides={
            "caption": "/help",
            "photo": [{"file_id": "photo-1", "width": 10, "height": 10, "file_size": 100}],
        },
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_QUEUE_URL
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["text"] == "/help"
    assert payload["attachments"][0]["file_id"] == "photo-1"
    assert harness.tuya.ensure_calls == 1


def test_help_from_unauthorized_user_is_ignored():
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(text="/help", from_id=999)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.urlopen.requests == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0


def test_stop_without_control_queue_url_replies_failure_and_does_not_enqueue():
    harness = make_deps(users={"111": "admin"}, control_queue_url=None)

    response = invoke(harness, make_event(make_update(text="/stop", from_id=111)))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 0
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["text"] == handler.STOP_FAILED_MESSAGE


# --- Environment wiring ---


def test_build_dependencies_wires_environment_variables(monkeypatch):
    ssm = FakeSsmClient(
        {
            ALLOWED_USERS_PARAM: json.dumps({"111": "admin"}),
            WEBHOOK_SECRET_PARAM: "s3cr3t-value",
        }
    )
    sqs = FakeSqsClient()
    clients = {"ssm": ssm, "sqs": sqs}
    monkeypatch.setattr(handler.boto3, "client", lambda service: clients[service])
    monkeypatch.setenv("ALLOWED_USERS_PARAM", ALLOWED_USERS_PARAM)
    monkeypatch.setenv("WEBHOOK_SECRET_PARAM", WEBHOOK_SECRET_PARAM)
    monkeypatch.setenv("POWER_STATE_PARAM", POWER_STATE_PARAM)
    monkeypatch.setenv("POWER_API_TOKEN_PARAM", POWER_API_TOKEN_PARAM)
    monkeypatch.setenv("TUYA_CLIENT_ID", "client-id")
    monkeypatch.setenv("TUYA_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("TUYA_DEVICE_ID", "device-id")
    monkeypatch.setenv("SQS_QUEUE_URL", TEST_QUEUE_URL)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.setenv("PARTNER_CHAT_ID", " 555 ")
    monkeypatch.delenv("TUYA_BASE_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_API_BASE", raising=False)

    deps = handler.get_dependencies()

    assert deps.queue_url == TEST_QUEUE_URL
    assert deps.control_queue_url is None
    assert deps.bot_token == TEST_BOT_TOKEN
    assert deps.telegram_api_base == "https://api.telegram.org"
    assert deps.tuya.base_url == "https://openapi.tuyaus.com"
    assert deps.tuya.client_id == "client-id"
    assert deps.tuya.device_id == "device-id"
    assert deps.webhook_secret_provider.get() == "s3cr3t-value"
    assert deps.users_store.partner_chat_id == 555
    assert deps.users_store.resolve_profile(111, "private", 111) == "admin"
    assert deps.users_store.resolve_profile(555, "private", 555) == "partner"
    assert {"Name": WEBHOOK_SECRET_PARAM, "WithDecryption": True} in ssm.calls
    assert {"Name": ALLOWED_USERS_PARAM, "WithDecryption": False} in ssm.calls


@pytest.mark.parametrize("raw_partner_chat_id", ["", "not-a-chat-id", "12.5"])
def test_build_dependencies_ignores_empty_or_invalid_partner_chat_id(
    monkeypatch, caplog, raw_partner_chat_id
):
    caplog.set_level(logging.DEBUG)
    ssm = FakeSsmClient(
        {
            ALLOWED_USERS_PARAM: json.dumps({"111": "admin"}),
            WEBHOOK_SECRET_PARAM: "s3cr3t-value",
        }
    )
    sqs = FakeSqsClient()
    clients = {"ssm": ssm, "sqs": sqs}
    monkeypatch.setattr(handler.boto3, "client", lambda service: clients[service])
    monkeypatch.setenv("ALLOWED_USERS_PARAM", ALLOWED_USERS_PARAM)
    monkeypatch.setenv("WEBHOOK_SECRET_PARAM", WEBHOOK_SECRET_PARAM)
    monkeypatch.setenv("POWER_STATE_PARAM", POWER_STATE_PARAM)
    monkeypatch.setenv("POWER_API_TOKEN_PARAM", POWER_API_TOKEN_PARAM)
    monkeypatch.setenv("TUYA_CLIENT_ID", "client-id")
    monkeypatch.setenv("TUYA_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("TUYA_DEVICE_ID", "device-id")
    monkeypatch.setenv("SQS_QUEUE_URL", TEST_QUEUE_URL)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.setenv("PARTNER_CHAT_ID", raw_partner_chat_id)

    deps = handler.get_dependencies()

    assert deps.users_store.partner_chat_id is None
    assert deps.users_store.resolve_profile(111, "private", 111) == "admin"
    if raw_partner_chat_id:
        assert "invalid_partner_chat_id_config" in caplog.text
        assert raw_partner_chat_id not in caplog.text


def test_build_dependencies_wires_group_profiles_parameter(monkeypatch):
    ssm = FakeSsmClient(
        {
            ALLOWED_USERS_PARAM: json.dumps({"111": "admin"}),
            GROUP_PROFILES_PARAM: json.dumps({"-100999": "admin"}),
            WEBHOOK_SECRET_PARAM: "s3cr3t-value",
        }
    )
    sqs = FakeSqsClient()
    clients = {"ssm": ssm, "sqs": sqs}
    monkeypatch.setattr(handler.boto3, "client", lambda service: clients[service])
    monkeypatch.setenv("ALLOWED_USERS_PARAM", ALLOWED_USERS_PARAM)
    monkeypatch.setenv("GROUP_PROFILES_PARAM", GROUP_PROFILES_PARAM)
    monkeypatch.setenv("WEBHOOK_SECRET_PARAM", WEBHOOK_SECRET_PARAM)
    monkeypatch.setenv("POWER_STATE_PARAM", POWER_STATE_PARAM)
    monkeypatch.setenv("POWER_API_TOKEN_PARAM", POWER_API_TOKEN_PARAM)
    monkeypatch.setenv("TUYA_CLIENT_ID", "client-id")
    monkeypatch.setenv("TUYA_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("TUYA_DEVICE_ID", "device-id")
    monkeypatch.setenv("SQS_QUEUE_URL", TEST_QUEUE_URL)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.delenv("PARTNER_CHAT_ID", raising=False)
    monkeypatch.delenv("TUYA_BASE_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_API_BASE", raising=False)

    deps = handler.get_dependencies()

    assert deps.users_store.resolve_profile(111, "supergroup", -100999) == "admin"
    assert deps.users_store.resolve_profile(111, "supergroup", -100111) == "casa"
    assert {"Name": GROUP_PROFILES_PARAM, "WithDecryption": False} in ssm.calls


def test_build_dependencies_without_group_profiles_env_disables_mapping(monkeypatch):
    ssm = FakeSsmClient(
        {
            ALLOWED_USERS_PARAM: json.dumps({"111": "admin"}),
            WEBHOOK_SECRET_PARAM: "s3cr3t-value",
        }
    )
    sqs = FakeSqsClient()
    clients = {"ssm": ssm, "sqs": sqs}
    monkeypatch.setattr(handler.boto3, "client", lambda service: clients[service])
    monkeypatch.setenv("ALLOWED_USERS_PARAM", ALLOWED_USERS_PARAM)
    monkeypatch.delenv("GROUP_PROFILES_PARAM", raising=False)
    monkeypatch.setenv("WEBHOOK_SECRET_PARAM", WEBHOOK_SECRET_PARAM)
    monkeypatch.setenv("POWER_STATE_PARAM", POWER_STATE_PARAM)
    monkeypatch.setenv("POWER_API_TOKEN_PARAM", POWER_API_TOKEN_PARAM)
    monkeypatch.setenv("TUYA_CLIENT_ID", "client-id")
    monkeypatch.setenv("TUYA_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("TUYA_DEVICE_ID", "device-id")
    monkeypatch.setenv("SQS_QUEUE_URL", TEST_QUEUE_URL)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.delenv("PARTNER_CHAT_ID", raising=False)
    monkeypatch.delenv("TUYA_BASE_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_API_BASE", raising=False)

    deps = handler.get_dependencies()

    assert deps.users_store.resolve_profile(111, "supergroup", -100999) == "casa"
    assert all(call["Name"] != GROUP_PROFILES_PARAM for call in ssm.calls)


def test_build_dependencies_wires_control_queue_url(monkeypatch):
    ssm = FakeSsmClient(
        {
            ALLOWED_USERS_PARAM: json.dumps({"111": "admin"}),
            WEBHOOK_SECRET_PARAM: "s3cr3t-value",
        }
    )
    sqs = FakeSqsClient()
    clients = {"ssm": ssm, "sqs": sqs}
    monkeypatch.setattr(handler.boto3, "client", lambda service: clients[service])
    monkeypatch.setenv("ALLOWED_USERS_PARAM", ALLOWED_USERS_PARAM)
    monkeypatch.setenv("WEBHOOK_SECRET_PARAM", WEBHOOK_SECRET_PARAM)
    monkeypatch.setenv("POWER_STATE_PARAM", POWER_STATE_PARAM)
    monkeypatch.setenv("POWER_API_TOKEN_PARAM", POWER_API_TOKEN_PARAM)
    monkeypatch.setenv("TUYA_CLIENT_ID", "client-id")
    monkeypatch.setenv("TUYA_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("TUYA_DEVICE_ID", "device-id")
    monkeypatch.setenv("SQS_QUEUE_URL", TEST_QUEUE_URL)
    monkeypatch.setenv("SQS_CONTROL_QUEUE_URL", f" {TEST_CONTROL_QUEUE_URL} ")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.delenv("PARTNER_CHAT_ID", raising=False)
    monkeypatch.delenv("GROUP_PROFILES_PARAM", raising=False)
    monkeypatch.delenv("TUYA_BASE_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_API_BASE", raising=False)

    deps = handler.get_dependencies()

    assert deps.queue_url == TEST_QUEUE_URL
    assert deps.control_queue_url == TEST_CONTROL_QUEUE_URL


# --- Reply context (reply_to) ---


def _payload_for_reply(harness, reply_to_message, *, extra_message=None, chat_type="private"):
    overrides = {"reply_to_message": reply_to_message}
    if extra_message:
        overrides.update(extra_message)
    update = make_update(
        text="pergunta atual",
        chat_type=chat_type,
        chat_id=-100123 if chat_type != "private" else 999,
        message_overrides=overrides,
    )
    response = invoke(harness, make_event(update))
    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    return json.loads(harness.sqs.sent[0]["MessageBody"])


def test_plain_topic_message_has_no_reply_to_key():
    harness = make_deps(users={"111": "guest"})
    update = make_update(
        chat_type="supergroup",
        chat_id=-100123,
        from_id=111,
        text="mensagem comum no tópico",
        message_overrides={"message_thread_id": 42, "is_topic_message": True},
    )
    invoke(harness, make_event(update))
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert "reply_to" not in payload
    assert payload["message_thread_id"] == 42


def test_reply_to_topic_anchor_is_ignored():
    harness = make_deps(users={"111": "guest"})
    anchor = {
        "message_id": 42,
        "chat": {"id": -100123, "type": "supergroup"},
        "date": 1_700_000_000,
        "forum_topic_created": {"name": "Agenda", "icon_color": 7322096},
    }

    payload = _payload_for_reply(
        harness,
        anchor,
        extra_message={"message_thread_id": 42, "is_topic_message": True},
        chat_type="supergroup",
    )

    assert "reply_to" not in payload


def test_reply_to_empty_topic_root_without_service_field_is_ignored():
    harness = make_deps(users={"111": "guest"})
    root = {
        "message_id": 42,
        "chat": {"id": -100123, "type": "supergroup"},
        "date": 1_700_000_000,
    }

    payload = _payload_for_reply(
        harness,
        root,
        extra_message={"message_thread_id": 42, "is_topic_message": True},
        chat_type="supergroup",
    )

    assert "reply_to" not in payload


@pytest.mark.parametrize(
    "service_fields",
    [
        {"forum_topic_created": {"name": "Agenda"}},
        {"forum_topic_edited": {"name": "Agenda 2"}},
        {"forum_topic_closed": {}},
        {"forum_topic_reopened": {}},
        {"general_forum_topic_hidden": {}},
    ],
)
def test_reply_to_forum_service_messages_without_content_is_ignored(service_fields):
    harness = make_deps(users={"111": "guest"})
    reply = {
        "message_id": 50,
        "chat": {"id": -100123, "type": "supergroup"},
        "date": 1_700_000_000,
        **service_fields,
    }

    payload = _payload_for_reply(
        harness,
        reply,
        extra_message={"message_thread_id": 42, "is_topic_message": True},
        chat_type="supergroup",
    )

    assert "reply_to" not in payload


def test_reply_to_user_text_enqueues_reply_context():
    harness = make_deps()
    reply = {
        "message_id": 321,
        "from": {"id": 222, "is_bot": False, "first_name": "Ana"},
        "chat": {"id": 999, "type": "private"},
        "date": 1_700_000_000,
        "text": "mensagem original do usuário",
    }

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"] == {
        "message_id": 321,
        "from_is_bot": False,
        "source": "text",
        "text": "mensagem original do usuário",
    }


def test_reply_to_bot_message_marks_bot_author():
    harness = make_deps()
    reply = {
        "message_id": 322,
        "from": {"id": 999000, "is_bot": True, "first_name": "Harpy"},
        "chat": {"id": 999, "type": "private"},
        "date": 1_700_000_000,
        "text": "resposta anterior do bot",
    }

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"]["from_is_bot"] is True
    assert payload["reply_to"]["source"] == "text"
    assert payload["reply_to"]["text"] == "resposta anterior do bot"


def test_reply_without_from_falls_back_to_not_bot():
    harness = make_deps()
    reply = {
        "message_id": 323,
        "chat": {"id": 999, "type": "private"},
        "text": "remetente ausente",
    }

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"]["from_is_bot"] is False


def test_reply_with_quote_uses_selected_snippet_over_message_text():
    harness = make_deps()
    reply = {
        "message_id": 324,
        "from": {"id": 222, "is_bot": True},
        "text": "texto completo da mensagem citada",
        "caption": "legenda ignorada",
    }

    payload = _payload_for_reply(
        harness,
        reply,
        extra_message={"quote": {"text": "  trecho selecionado  ", "position": 4}},
    )

    assert payload["reply_to"] == {
        "message_id": 324,
        "from_is_bot": True,
        "source": "quote",
        "text": "trecho selecionado",
    }


def test_reply_with_blank_quote_falls_back_to_reply_text():
    harness = make_deps()
    reply = {"message_id": 325, "from": {"id": 222, "is_bot": False}, "text": "texto real"}

    payload = _payload_for_reply(harness, reply, extra_message={"quote": {"text": "   "}})

    assert payload["reply_to"]["source"] == "text"
    assert payload["reply_to"]["text"] == "texto real"


def test_reply_to_photo_with_caption_includes_indicator():
    harness = make_deps()
    reply = {
        "message_id": 326,
        "from": {"id": 222, "is_bot": False},
        "caption": "olha essa foto",
        "photo": [
            {"file_id": "small", "width": 90, "height": 90},
            {"file_id": "large", "width": 1280, "height": 960},
        ],
    }

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"] == {
        "message_id": 326,
        "from_is_bot": False,
        "source": "caption",
        "text": "olha essa foto",
        "media": "[foto]",
    }


def test_reply_to_bot_markdown_document_includes_filename_and_caption():
    harness = make_deps()
    reply = {
        "message_id": 327,
        "from": {"id": 999000, "is_bot": True},
        "caption": "Resumo longo\n\nFull response attached: harpy-admin-20261221-120000.md",
        "document": {
            "file_id": "doc-md",
            "file_name": "harpy-admin-20261221-120000.md",
            "mime_type": "text/markdown",
        },
    }

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"]["from_is_bot"] is True
    assert payload["reply_to"]["source"] == "caption"
    assert payload["reply_to"]["media"] == "[documento: harpy-admin-20261221-120000.md]"
    assert payload["reply_to"]["text"].startswith("Resumo longo")


def test_reply_to_media_without_caption_uses_media_source():
    harness = make_deps()
    reply = {
        "message_id": 328,
        "from": {"id": 222, "is_bot": False},
        "photo": [{"file_id": "only", "width": 800, "height": 600}],
    }

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"] == {
        "message_id": 328,
        "from_is_bot": False,
        "source": "media",
        "text": "",
        "media": "[foto]",
    }


@pytest.mark.parametrize(
    ("media_fields", "expected"),
    [
        ({"audio": {"file_id": "a1", "file_name": "musica.mp3"}}, "[áudio: musica.mp3]"),
        ({"audio": {"file_id": "a1"}}, "[áudio]"),
        ({"voice": {"file_id": "v1"}}, "[voz]"),
        ({"document": {"file_id": "d1"}}, "[documento]"),
        (
            {"document": {"file_id": "d1", "file_name": "relatorio final.pdf"}},
            "[documento: relatorio final.pdf]",
        ),
        ({"video": {"file_id": "v1", "file_name": "clip.mp4"}}, "[vídeo: clip.mp4]"),
    ],
)
def test_reply_media_indicators(media_fields, expected):
    harness = make_deps()
    reply = {"message_id": 329, "from": {"id": 222, "is_bot": False}, **media_fields}

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"]["source"] == "media"
    assert payload["reply_to"]["text"] == ""
    assert payload["reply_to"]["media"] == expected


def test_reply_media_filename_is_sanitized_and_bounded():
    harness = make_deps()
    filename = "pasta/" + "a" * 120 + "\n[evil].md"
    reply = {
        "message_id": 330,
        "document": {"file_id": "d1", "file_name": filename},
    }

    payload = _payload_for_reply(harness, reply)

    media = payload["reply_to"]["media"]
    assert media.startswith("[documento: pasta/")
    assert "\n" not in media
    assert media.endswith("…]")
    assert len(media) <= len("[documento: ]") + handler.MAX_REPLY_MEDIA_FILENAME_CHARS + 1


def test_reply_text_is_truncated_to_800_characters_with_ellipsis():
    harness = make_deps()
    long_text = "á" * 900
    reply = {"message_id": 331, "from": {"id": 222, "is_bot": False}, "text": long_text}

    payload = _payload_for_reply(harness, reply)

    text = payload["reply_to"]["text"]
    assert len(text) == 800
    assert text == "á" * 799 + "…"


def test_reply_text_at_800_characters_is_not_truncated():
    harness = make_deps()
    exact = "b" * 800
    reply = {"message_id": 332, "text": exact}

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"]["text"] == exact


def test_reply_context_is_not_recursive():
    harness = make_deps()
    nested = {
        "message_id": 100,
        "from": {"id": 111, "is_bot": False},
        "text": "mensagem ainda mais antiga",
    }
    reply = {
        "message_id": 333,
        "from": {"id": 222, "is_bot": False},
        "text": "resposta direta",
        "reply_to_message": nested,
    }

    payload = _payload_for_reply(harness, reply)

    assert payload["reply_to"] == {
        "message_id": 333,
        "from_is_bot": False,
        "source": "text",
        "text": "resposta direta",
    }
    assert "mensagem ainda mais antiga" not in json.dumps(payload["reply_to"], ensure_ascii=False)


def test_external_reply_without_reply_to_message_does_not_break():
    harness = make_deps()
    update = make_update(
        text="respondendo a outro chat",
        message_overrides={
            "external_reply": {
                "origin": {"type": "channel", "chat": {"id": -100555, "type": "channel"}},
                "message_id": 77,
            }
        },
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert "reply_to" not in payload


def test_reply_to_message_without_content_is_ignored():
    harness = make_deps()
    reply = {"message_id": 334, "from": {"id": 222, "is_bot": False}, "text": "   "}

    payload = _payload_for_reply(harness, reply)

    assert "reply_to" not in payload


def test_reply_text_is_never_logged(caplog):
    harness = make_deps()
    secret_reply = "segredo-da-mensagem-citada-987"
    reply = {"message_id": 335, "from": {"id": 222, "is_bot": False}, "text": secret_reply}

    with caplog.at_level("DEBUG"):
        _payload_for_reply(harness, reply)

    assert secret_reply not in caplog.text
