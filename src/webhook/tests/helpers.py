"""Shared fakes and builders for the webhook Lambda tests."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

import handler
import users_store

ALLOWED_USERS_PARAM = "/harpy-bot/allowed-users"
GROUP_PROFILES_PARAM = "/harpy-bot/group-profiles"
WEBHOOK_SECRET_PARAM = "/harpy-bot/telegram-webhook-secret"
TEST_WEBHOOK_SECRET = "expected-webhook-secret"
TEST_BOT_TOKEN = "123456:TEST-BOT-TOKEN"
TEST_QUEUE_URL = "https://sqs.sa-east-1.amazonaws.com/123456789012/harpy-bot-queue"
TEST_CONTROL_QUEUE_URL = (
    "https://sqs.sa-east-1.amazonaws.com/123456789012/harpy-bot-control-queue"
)
DEFAULT_USERS = {"111": "admin", "222": "guest"}
DEFAULT_GROUP_PROFILES: dict[str, str] = {}


class FakeSsmClient:
    def __init__(
        self,
        parameters: dict[str, str] | None = None,
        failures: dict[str, BaseException] | None = None,
    ) -> None:
        self.parameters = dict(parameters or {})
        self.failures = dict(failures or {})
        self.calls: list[dict[str, Any]] = []

    def get_parameter(self, *, Name: str, WithDecryption: bool = False) -> dict[str, Any]:
        self.calls.append({"Name": Name, "WithDecryption": WithDecryption})
        if Name in self.failures:
            raise self.failures[Name]
        return {"Parameter": {"Name": Name, "Value": self.parameters[Name]}}


class FakeSqsClient:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.error: BaseException | None = None

    def send_message(self, **kwargs: Any) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        self.sent.append(kwargs)
        return {"MessageId": "fake-message-id"}


class FakeTuya:
    def __init__(
        self,
        already_on: bool = False,
        error: BaseException | None = None,
        switch_state: bool = True,
        switch_error: BaseException | None = None,
    ) -> None:
        self.already_on = already_on
        self.error = error
        self.switch_state = switch_state
        self.switch_error = switch_error
        self.ensure_calls = 0
        self.switch_calls = 0

    def ensure_switch_on(self) -> bool:
        self.ensure_calls += 1
        if self.error is not None:
            raise self.error
        return self.already_on

    def get_switch_state(self) -> bool:
        self.switch_calls += 1
        if self.switch_error is not None:
            raise self.switch_error
        return self.switch_state


class FakeAwsClientError(Exception):
    """Simulates botocore.exceptions.ClientError (.response attribute with HTTP status)."""

    def __init__(self, code: str, http_status: int) -> None:
        super().__init__(f"fake aws error {code}")
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": http_status},
        }


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b"") -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class FakeUrlOpen:
    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.requests: list[Any] = []

    def __call__(self, request: Any, timeout: float | None = None) -> Any:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        result = self.responses.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


@dataclass
class Harness:
    deps: handler.Dependencies
    ssm: FakeSsmClient
    sqs: FakeSqsClient
    tuya: FakeTuya
    urlopen: FakeUrlOpen
    clock: FakeClock
    bot_token: str

    def use(self) -> "Harness":
        handler.set_dependencies(self.deps)
        return self


def make_deps(
    *,
    users: dict[str, str] | None = None,
    users_raw: str | None = None,
    group_profiles: dict[str, str] | None = None,
    group_profiles_raw: str | None = None,
    partner_chat_id: int | None = None,
    webhook_secret: str | None = TEST_WEBHOOK_SECRET,
    already_on: bool = False,
    tuya_error: BaseException | None = None,
    switch_state: bool = True,
    switch_error: BaseException | None = None,
    sqs_error: BaseException | None = None,
    ssm_failures: dict[str, BaseException] | None = None,
    urlopen: FakeUrlOpen | None = None,
    clock: FakeClock | None = None,
    bot_token: str = TEST_BOT_TOKEN,
    control_queue_url: str | None = TEST_CONTROL_QUEUE_URL,
) -> Harness:
    clock = clock or FakeClock()
    parameters: dict[str, str] = {}
    if users_raw is not None:
        parameters[ALLOWED_USERS_PARAM] = users_raw
    else:
        parameters[ALLOWED_USERS_PARAM] = json.dumps(DEFAULT_USERS if users is None else users)
    if group_profiles_raw is not None:
        parameters[GROUP_PROFILES_PARAM] = group_profiles_raw
    else:
        parameters[GROUP_PROFILES_PARAM] = json.dumps(
            DEFAULT_GROUP_PROFILES if group_profiles is None else group_profiles
        )
    if webhook_secret is not None:
        parameters[WEBHOOK_SECRET_PARAM] = webhook_secret

    ssm = FakeSsmClient(parameters, failures=ssm_failures)
    sqs = FakeSqsClient()
    sqs.error = sqs_error
    tuya = FakeTuya(
        already_on=already_on,
        error=tuya_error,
        switch_state=switch_state,
        switch_error=switch_error,
    )
    urlopen = urlopen if urlopen is not None else FakeUrlOpen([FakeResponse(200, b'{"ok": true}')])

    deps = handler.Dependencies(
        users_store=users_store.UsersStore(
            ssm,
            ALLOWED_USERS_PARAM,
            partner_chat_id=partner_chat_id,
            group_profiles_parameter_name=GROUP_PROFILES_PARAM,
            clock=clock,
        ),
        webhook_secret_provider=users_store.CachedParameter(
            ssm,
            WEBHOOK_SECRET_PARAM,
            ttl_seconds=users_store.ALLOWED_USERS_CACHE_TTL_SECONDS,
            with_decryption=True,
            clock=clock,
        ),
        tuya=tuya,
        sqs_client=sqs,
        queue_url=TEST_QUEUE_URL,
        bot_token=bot_token,
        control_queue_url=control_queue_url,
        telegram_api_base="https://api.telegram.org",
        urlopen=urlopen,
    )
    return Harness(
        deps=deps,
        ssm=ssm,
        sqs=sqs,
        tuya=tuya,
        urlopen=urlopen,
        clock=clock,
        bot_token=bot_token,
    )


def make_update(
    *,
    text: Any = "hello harpy",
    from_id: Any = 111,
    chat_id: Any = 999,
    chat_type: str = "private",
    message_id: Any = 789,
    from_field_present: bool = True,
    message_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": message_id,
        "chat": {"id": chat_id, "type": chat_type},
        "date": 1_700_000_000,
    }
    if from_field_present:
        message["from"] = {"id": from_id, "is_bot": False, "first_name": "Tester"}
    if text is not None:
        message["text"] = text
    if message_overrides:
        message.update(message_overrides)
    return {"update_id": 1, "message": message}


def make_event(
    update: Any = None,
    *,
    secret: str | None = TEST_WEBHOOK_SECRET,
    headers: dict[str, str] | None = None,
    method: str = "POST",
    raw_body: str | None = None,
    is_base64: bool = False,
) -> dict[str, Any]:
    if raw_body is None:
        raw_body = json.dumps(update if update is not None else make_update())
    body = raw_body
    if is_base64:
        body = base64.b64encode(raw_body.encode("utf-8")).decode("ascii")
    if headers is None:
        headers = {}
        if secret is not None:
            headers["x-telegram-bot-api-secret-token"] = secret
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": "/",
        "requestContext": {"http": {"method": method, "path": "/", "sourceIp": "127.0.0.1"}},
        "headers": headers,
        "body": body,
        "isBase64Encoded": is_base64,
    }


def get_header(request: Any, name: str) -> str | None:
    for key, value in request.header_items():
        if key.lower() == name.lower():
            return value
    return None
