import json
import logging
import urllib.error

import pytest

import handler
import tuya_client
from helpers import (
    ALLOWED_USERS_PARAM,
    GROUP_PROFILES_PARAM,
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
                message_overrides={"document": {"file_id": "doc", "mime_type": "application/pdf"}},
            ),
            id="document_not_image",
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


# --- Stop command (/stop, /cancel) ---


def test_stop_command_enqueues_control_payload_and_acknowledges_in_topic():
    harness = make_deps(
        users={"111": "admin"},
        group_profiles={"-100999": "admin"},
        switch_state=True,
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
    assert payload == {
        "v": 1,
        "command": "stop",
        "scope": "topic",
        "profile": "admin",
        "chat_id": -100999,
        "chat_type": "supergroup",
        "from_id": 111,
        "message_id": 321,
        "message_thread_id": 77,
        "requested_at": payload["requested_at"],
    }
    assert isinstance(payload["requested_at"], int)
    assert payload["requested_at"] > 0
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 1
    assert len(harness.urlopen.requests) == 1
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["chat_id"] == -100999
    assert telegram_payload["message_thread_id"] == 77
    assert telegram_payload["text"] == handler.STOP_REQUESTED_MESSAGE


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
    assert json.loads(harness.sqs.sent[0]["MessageBody"])["scope"] == "topic"
    assert harness.tuya.ensure_calls == 0


def test_stop_all_admin_uses_global_scope_and_acknowledges():
    harness = make_deps(users={"111": "admin"})

    response = invoke(
        harness, make_event(make_update(text="/stop all", from_id=111, chat_id=555))
    )

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    payload = json.loads(harness.sqs.sent[0]["MessageBody"])
    assert payload["scope"] == "all"
    assert payload["profile"] == "admin"
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["text"] == handler.STOP_ALL_REQUESTED_MESSAGE
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 1


def test_stop_all_is_rejected_for_non_admin_profile(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(users={"222": "guest"})

    response = invoke(
        harness, make_event(make_update(text="/stop all", from_id=222, chat_id=555))
    )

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


def test_stop_when_pc_is_off_replies_nothing_running_without_enqueue():
    harness = make_deps(users={"111": "admin"}, switch_state=False, already_on=False)
    update = make_update(
        chat_type="supergroup",
        chat_id=-100999,
        from_id=111,
        text="/stop",
        message_overrides={"message_thread_id": 88},
    )

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.tuya.switch_calls == 1
    assert len(harness.urlopen.requests) == 1
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["chat_id"] == -100999
    assert telegram_payload["message_thread_id"] == 88
    assert telegram_payload["text"] == handler.NOTHING_RUNNING_MESSAGE


def test_stop_continues_when_tuya_state_read_fails(caplog):
    caplog.set_level(logging.DEBUG)
    harness = make_deps(
        users={"111": "admin"},
        switch_error=tuya_client.TuyaError("tuya_http_error", status_code=502),
    )

    response = invoke(harness, make_event(make_update(text="/stop", from_id=111)))

    assert response["statusCode"] == 200
    assert harness.tuya.ensure_calls == 0
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_CONTROL_QUEUE_URL
    telegram_payload = json.loads(harness.urlopen.requests[0].data.decode("utf-8"))
    assert telegram_payload["text"] == handler.STOP_REQUESTED_MESSAGE
    assert "action=tuya" in caplog.text
    assert "exception_type=TuyaError" in caplog.text
    assert "status_code=502" in caplog.text
    assert "tuya_http_error" not in caplog.text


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


@pytest.mark.parametrize("text", ["/stopwatch", "please /stop", "/help"])
def test_non_stop_slash_text_keeps_normal_enqueue(text):
    harness = make_deps(users={"111": "admin"})

    response = invoke(harness, make_event(make_update(text=text, from_id=111)))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_QUEUE_URL
    assert json.loads(harness.sqs.sent[0]["MessageBody"])["text"] == text
    assert harness.tuya.ensure_calls == 1


def test_stop_without_control_queue_url_keeps_legacy_enqueue():
    harness = make_deps(users={"111": "admin"}, control_queue_url=None, already_on=True)

    response = invoke(harness, make_event(make_update(text="/stop", from_id=111)))

    assert response["statusCode"] == 200
    assert len(harness.sqs.sent) == 1
    assert harness.sqs.sent[0]["QueueUrl"] == TEST_QUEUE_URL
    assert json.loads(harness.sqs.sent[0]["MessageBody"])["text"] == "/stop"
    assert harness.tuya.ensure_calls == 1
    assert harness.tuya.switch_calls == 0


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
