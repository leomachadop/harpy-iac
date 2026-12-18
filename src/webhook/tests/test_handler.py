import json
import logging
import urllib.error

import pytest

import handler
import tuya_client
from helpers import (
    ALLOWED_USERS_PARAM,
    TEST_BOT_TOKEN,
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
            make_update(text=None, message_overrides={"photo": [{"file_id": "abc"}]}),
            id="photo",
        ),
        pytest.param(
            make_update(text=None, message_overrides={"sticker": {"file_id": "st"}}),
            id="sticker",
        ),
        pytest.param(
            make_update(text=None, message_overrides={"document": {"file_id": "doc"}}),
            id="document",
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


def test_photo_with_caption_is_ignored():
    harness = make_deps()
    update = make_update(text=None, message_overrides={"photo": [{"file_id": "a"}], "caption": "legenda"})

    response = invoke(harness, make_event(update))

    assert response["statusCode"] == 200
    assert harness.sqs.sent == []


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
