"""HarpyBot webhook Lambda.

Flow: Telegram -> Function URL -> Lambda.
1. Validates the X-Telegram-Bot-Api-Secret-Token header against the secret in SSM.
2. Processes updates with message.text, a caption, image attachments (photos and
   image documents) or supported document attachments (text documents such as .md,
   .txt, .csv and .json, and office documents such as .pdf, .docx, .xlsx, .xls and
   .pptx) from users in the SSM allowlist. Files are never downloaded by the Lambda;
   only attachment metadata is forwarded.
   Authorized inline-button callback_query updates are also forwarded.
3. Powers on the PC via the Tuya Cloud API if switch_1 is off (and notifies on Telegram).
4. Enqueues the versioned payload in SQS.

Admin control commands (``/stop``, ``/pcoff``, ``/pccancel``) and the ``/help``
(``/ajuda``, ``/start``) command list are answered directly by the Lambda, before
the Tuya wake check, and are never enqueued.

Privacy: never logs message text, tokens or secrets. Logs contain only
the exception type and status code.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable

import boto3

from power_store import (
    PENDING_POWER_STATUSES,
    POWER_STATUS_CANCELLED,
    POWER_STATUS_COMPLETED,
    POWER_STATUS_REQUESTED,
    POWER_STATUS_SCHEDULED,
    PowerStateStore,
    canonical_uuid,
    normalize_power_state,
)
from tuya_client import DEFAULT_TUYA_BASE_URL, TuyaClient
from users_store import ALLOWED_USERS_CACHE_TTL_SECONDS, CachedParameter, UsersStore

logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL") or "INFO")

SECRET_HEADER = "x-telegram-bot-api-secret-token"
AUTHORIZATION_HEADER = "authorization"
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
PAYLOAD_VERSION = 1
CONTROL_PAYLOAD_VERSION = 1
POWER_DELAY_PAYLOAD_VERSION = 1
SWITCH_OFF_ACTION = "switch_off"
POWER_OFF_TTL_SECONDS = 60
DEFAULT_POWER_OFF_DELAY_SECONDS = 180
MAX_POWER_OFF_DELAY_SECONDS = 900
POWER_SCHEDULE_OFF_PATH = "/power/schedule-off"
POWER_CANCEL_OFF_PATH = "/power/cancel-off"
TELEGRAM_TIMEOUT_SECONDS = 5
POWER_ON_MESSAGE = "Turning the PC on, please wait about 30 seconds."
STOP_ALL_REQUESTED_MESSAGE = "Stop requested for all running tasks."
STOP_ALL_REJECTED_MESSAGE = "Only the admin profile can stop all running tasks."
STOP_USAGE_MESSAGE = "Usage: /stop [all] (or /cancel [all])"
STOP_FAILED_MESSAGE = "Could not request stop right now. Please try again."
STOP_COMMAND_NAMES = frozenset({"/stop", "/cancel"})
POWER_COMMAND_NAMES = frozenset({"/pcoff", "/pccancel"})
POWER_ADMIN_ONLY_MESSAGE = "Only the admin profile can control the PC power."
POWER_USAGE_MESSAGE = "Usage: /pcoff to shut down the PC, or /pccancel to cancel a pending shutdown."
PC_ALREADY_OFF_MESSAGE = "The PC is already offline (the Tuya outlet is off). Nothing was scheduled."
PC_OFF_SCHEDULED_MESSAGE = (
    "SHUTTING DOWN the PC: the stack will stop and the plug will be cut after the wait. "
    "To abort, send /pccancel."
)
PC_OFF_FAILED_MESSAGE = "Could not request the PC shutdown right now. Please try again."
PC_CHECK_FAILED_MESSAGE = "Could not check the PC power state right now. Please try again."
PC_CANCELLED_MESSAGE = "PC shutdown CANCELLED. The PC stays on."
PC_CANCEL_FAILED_MESSAGE = "Could not cancel the PC shutdown right now. Please try again."
HELP_COMMAND_NAMES = frozenset({"/help", "/ajuda", "/start"})
HELP_ADMIN_MESSAGE = (
    "Commands:\n"
    "/help - show this help\n"
    "/stop (or /stop all) - interrupt the running tasks\n"
    "/pcoff - shut down the PC and cut its plug (can be cancelled with /pccancel)\n"
    "/pccancel - cancel a PC shutdown requested with /pcoff"
)
HELP_USER_MESSAGE = "Commands:\n/help - show this help"
MAX_ATTACHMENTS = 10
IMAGE_MIME_PREFIX = "image/"
MAX_REPLY_TEXT_CHARS = 800
MAX_REPLY_MEDIA_FILENAME_CHARS = 80
REPLY_TRUNCATION_SUFFIX = "…"
MAX_ATTACHMENT_FILENAME_CHARS = 200
ATTACHMENT_CATEGORY_IMAGE = "image"
ATTACHMENT_CATEGORY_TEXT = "text"
ATTACHMENT_CATEGORY_OFFICE = "office"
# Document classification relies on the file name extension first: Telegram often sends
# text files such as .md as application/octet-stream, text/plain or without mime_type.
TEXT_DOCUMENT_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".csv", ".json"})
OFFICE_DOCUMENT_EXTENSIONS = frozenset({".pdf", ".docx", ".xlsx", ".xls", ".pptx"})
TEXT_DOCUMENT_MIME_TYPES = frozenset({"application/json"})
OFFICE_DOCUMENT_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)


@dataclass(frozen=True)
class StopCommand:
    """Parsed ``/stop`` (or ``/cancel``) command."""

    scope: str
    error: str | None = None


@dataclass(frozen=True)
class PowerCommand:
    """Parsed ``/pcoff`` or ``/pccancel`` command."""

    action: str
    error: str | None = None


class TelegramError(Exception):
    """Failure calling the Telegram API (no token/URL in the message)."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class Dependencies:
    """External Lambda dependencies, injectable for tests."""

    def __init__(
        self,
        *,
        users_store: Any,
        webhook_secret_provider: Any,
        tuya: Any,
        sqs_client: Any,
        queue_url: str,
        bot_token: str,
        control_queue_url: str | None = None,
        power_state_store: PowerStateStore | None = None,
        power_api_token_provider: Any | None = None,
        power_delay_queue_url: str | None = None,
        clock: Callable[[], float] = time.time,
        uuid_factory: Callable[[], str] | None = None,
        telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.users_store = users_store
        self.webhook_secret_provider = webhook_secret_provider
        self.tuya = tuya
        self.sqs_client = sqs_client
        self.queue_url = queue_url
        self.control_queue_url = control_queue_url
        self.power_state_store = power_state_store
        self.power_api_token_provider = power_api_token_provider
        self.power_delay_queue_url = power_delay_queue_url
        self.clock = clock
        self.uuid_factory = uuid_factory or (lambda: str(uuid.uuid4()))
        self.bot_token = bot_token
        self.telegram_api_base = telegram_api_base
        self.urlopen = urlopen


_dependencies: Dependencies | None = None


def _build_dependencies() -> Dependencies:
    ssm_client = boto3.client("ssm")
    return Dependencies(
        users_store=UsersStore(
            ssm_client,
            os.environ["ALLOWED_USERS_PARAM"],
            partner_chat_id=_parse_optional_chat_id(os.environ.get("PARTNER_CHAT_ID")),
            group_profiles_parameter_name=os.environ.get("GROUP_PROFILES_PARAM") or None,
        ),
        webhook_secret_provider=CachedParameter(
            ssm_client,
            os.environ["WEBHOOK_SECRET_PARAM"],
            ttl_seconds=ALLOWED_USERS_CACHE_TTL_SECONDS,
            with_decryption=True,
        ),
        tuya=TuyaClient(
            client_id=os.environ["TUYA_CLIENT_ID"],
            client_secret=os.environ["TUYA_CLIENT_SECRET"],
            device_id=os.environ["TUYA_DEVICE_ID"],
            base_url=os.environ.get("TUYA_BASE_URL") or DEFAULT_TUYA_BASE_URL,
        ),
        sqs_client=boto3.client("sqs"),
        queue_url=os.environ["SQS_QUEUE_URL"],
        bot_token=os.environ["TELEGRAM_BOT_TOKEN"],
        control_queue_url=_optional_value(os.environ.get("SQS_CONTROL_QUEUE_URL")),
        power_state_store=PowerStateStore(
            ssm_client,
            os.environ["POWER_STATE_PARAM"],
        ),
        power_api_token_provider=CachedParameter(
            ssm_client,
            os.environ["POWER_API_TOKEN_PARAM"],
            ttl_seconds=ALLOWED_USERS_CACHE_TTL_SECONDS,
            with_decryption=True,
        ),
        power_delay_queue_url=_optional_value(os.environ.get("SQS_POWER_DELAY_QUEUE_URL")),
        telegram_api_base=os.environ.get("TELEGRAM_API_BASE") or DEFAULT_TELEGRAM_API_BASE,
    )


def get_dependencies() -> Dependencies:
    global _dependencies
    if _dependencies is None:
        _dependencies = _build_dependencies()
    return _dependencies


def set_dependencies(dependencies: Dependencies | None) -> None:
    """Allows injecting fake dependencies in tests."""
    global _dependencies
    _dependencies = dependencies


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    path = _request_path(event)
    if _is_power_path(path):
        try:
            return _handle_power_request(event, path)
        except Exception as exc:  # noqa: BLE001 - power routes must not report success on failure
            _log_failure("unhandled_power", exc)
            return _json_response(500, {"ok": False})
    try:
        return _handle(event)
    except Exception as exc:  # noqa: BLE001 - never let an exception escape to Telegram
        _log_failure("unhandled", exc)
        return _json_response(200, {"ok": True})


def _handle(event: dict[str, Any]) -> dict[str, Any]:
    if _http_method(event) != "POST":
        return _json_response(200, {"ok": True})

    provided_secret = _header(event, SECRET_HEADER)
    deps = get_dependencies()
    try:
        expected_secret = deps.webhook_secret_provider.get()
    except Exception as exc:  # noqa: BLE001
        _log_failure("load_webhook_secret", exc)
        return _json_response(200, {"ok": True})

    if not provided_secret or not hmac.compare_digest(
        provided_secret.encode("utf-8"), expected_secret.encode("utf-8")
    ):
        logger.warning("webhook_secret_rejected")
        return _json_response(403, {"ok": False})

    update = _parse_update(event)
    if update is None:
        return _json_response(200, {"ok": True})

    if "callback_query" in update:
        return _handle_callback_query(deps, update)

    message = update.get("message")
    if not isinstance(message, dict):
        return _json_response(200, {"ok": True})

    text = _extract_text(message)
    attachments = _extract_attachments(message)
    if not text.strip() and not attachments:
        logger.info("ignored_non_text_update")
        return _json_response(200, {"ok": True})

    from_id = _extract_from_id(message)
    chat = message.get("chat")
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    chat_type = chat.get("type") if isinstance(chat, dict) else None
    message_id = message.get("message_id")
    if (
        from_id is None
        or not _is_int(chat_id)
        or not isinstance(chat_type, str)
        or not _is_int(message_id)
    ):
        logger.info("ignored_malformed_message")
        return _json_response(200, {"ok": True})

    thread_id_valid, message_thread_id = _extract_message_thread_id(message)
    if not thread_id_valid:
        logger.info("ignored_malformed_message")
        return _json_response(200, {"ok": True})

    try:
        profile = deps.users_store.resolve_profile(from_id, chat_type, chat_id)
    except Exception as exc:  # noqa: BLE001
        _log_failure("load_allowed_users", exc)
        return _json_response(200, {"ok": True})

    if profile is None:
        logger.info("ignored_unauthorized_user")
        return _json_response(200, {"ok": True})

    stop_command = _parse_stop_command(message.get("text"))
    if stop_command is not None:
        _handle_stop_command(
            deps,
            stop_command,
            profile=profile,
            chat_id=chat_id,
            chat_type=chat_type,
            from_id=from_id,
            message_id=message_id,
            message_thread_id=message_thread_id,
        )
        return _json_response(200, {"ok": True})

    help_command = _parse_slash_command(message.get("text"), HELP_COMMAND_NAMES)
    if help_command is not None:
        _handle_help_command(
            deps,
            profile=profile,
            chat_id=chat_id,
            message_thread_id=message_thread_id,
        )
        return _json_response(200, {"ok": True})

    power_command = _parse_power_command(message.get("text"))
    if power_command is not None:
        _handle_power_command(
            deps,
            power_command,
            profile=profile,
            chat_id=chat_id,
            chat_type=chat_type,
            from_id=from_id,
            message_id=message_id,
            message_thread_id=message_thread_id,
        )
        return _json_response(200, {"ok": True})

    reply_to = _extract_reply_context(message)

    # The power-on notice is best-effort: Tuya/Telegram failures do not block enqueueing.
    _ensure_pc_awake(deps, chat_id, message_thread_id)

    payload = {
        "v": PAYLOAD_VERSION,
        "profile": profile,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "from_id": from_id,
        "message_id": message_id,
        "message_thread_id": message_thread_id,
        "text": text,
        "raw_update": update,
    }
    if attachments:
        payload["attachments"] = attachments
    if reply_to is not None:
        payload["reply_to"] = reply_to
    try:
        deps.sqs_client.send_message(
            QueueUrl=deps.queue_url,
            MessageBody=json.dumps(payload, ensure_ascii=False),
        )
        logger.info("message_enqueued")
    except Exception as exc:  # noqa: BLE001
        _log_failure("sqs_send_message", exc)

    return _json_response(200, {"ok": True})


def _handle_callback_query(deps: Dependencies, update: dict[str, Any]) -> dict[str, Any]:
    """Authorize and forward an inline-button click using the clicking user."""
    ignored = _json_response(200, {"ok": True})

    def malformed() -> dict[str, Any]:
        logger.info("ignored_malformed_callback_query")
        return ignored

    callback = update.get("callback_query")
    if not isinstance(callback, dict) or "message" in update:
        return malformed()

    callback_id = callback.get("id")
    data = callback.get("data")
    # The original message was usually sent by the bot; authorize the user who clicked.
    from_id = _extract_from_id(callback)
    message = callback.get("message")
    if (
        not isinstance(callback_id, str)
        or not callback_id.strip()
        or not isinstance(data, str)
        or not data.strip()
        or from_id is None
        or from_id <= 0
        or len(str(from_id)) > 64
        or not isinstance(message, dict)
    ):
        return malformed()
    try:
        data_bytes = data.encode("utf-8")
        callback_id.encode("utf-8")
    except UnicodeEncodeError:
        return malformed()
    if len(data_bytes) > 64:
        return malformed()

    chat = message.get("chat")
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    chat_type = chat.get("type") if isinstance(chat, dict) else None
    message_id = message.get("message_id")
    if (
        not _is_int(chat_id)
        or not isinstance(chat_type, str)
        or chat_type not in ("private", "group", "supergroup")
        or not _is_int(message_id)
        or message_id <= 0
        or "inline_message_id" in callback
    ):
        return malformed()

    thread_id_valid, message_thread_id = _extract_message_thread_id(message)
    if not thread_id_valid:
        return malformed()

    try:
        profile = deps.users_store.resolve_profile(from_id, chat_type, chat_id)
    except Exception as exc:  # noqa: BLE001
        _log_failure("load_allowed_users", exc)
        return ignored

    if not isinstance(profile, str) or profile not in ("admin", "guest", "casa", "partner"):
        logger.info("ignored_unauthorized_user")
        return ignored

    _ensure_pc_awake(deps, chat_id, message_thread_id)

    payload = {
        "v": PAYLOAD_VERSION,
        "profile": profile,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "from_id": from_id,
        "message_id": message_id,
        "message_thread_id": message_thread_id,
        "text": "",
        "raw_update": update,
        "callback_query": {
            "id": callback_id,
            "data": data,
            "message_id": message_id,
        },
    }
    try:
        deps.sqs_client.send_message(
            QueueUrl=deps.queue_url,
            MessageBody=json.dumps(payload, ensure_ascii=False),
        )
        logger.info("callback_query_enqueued")
    except Exception as exc:  # noqa: BLE001
        _log_failure("sqs_send_message", exc)
    return ignored


def _ensure_pc_awake(
    deps: Dependencies, chat_id: int, message_thread_id: int | None = None
) -> None:
    try:
        already_on = deps.tuya.ensure_switch_on()
    except Exception as exc:  # noqa: BLE001
        _log_failure("tuya", exc)
        return

    if already_on:
        logger.info("pc_already_on")
        return

    logger.info("pc_power_on_requested")
    try:
        _send_telegram_message(deps, chat_id, POWER_ON_MESSAGE, message_thread_id)
        logger.info("telegram_power_on_notice_sent")
    except Exception as exc:  # noqa: BLE001
        _log_failure("telegram_send_message", exc)


def _parse_slash_command(
    raw_text: Any, names: frozenset[str]
) -> tuple[str, bool, list[str]] | None:
    """Parse a slash command; return ``(command, mention_missing, args)`` or None."""
    if not isinstance(raw_text, str):
        return None
    stripped = raw_text.lstrip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split()
    if not parts:
        return None
    token = parts[0]
    command, at_sign, mention = token.partition("@")
    command = command.lower()
    if command not in names:
        return None
    return command, bool(at_sign and not mention), parts[1:]


def _parse_stop_command(raw_text: Any) -> StopCommand | None:
    """Parse ``/stop`` / ``/cancel`` commands; ``/stop`` and ``/stop all`` are aliases."""
    parsed = _parse_slash_command(raw_text, STOP_COMMAND_NAMES)
    if parsed is None:
        return None
    _command, mention_missing, args = parsed
    if mention_missing:
        return StopCommand(scope="all", error="invalid_mention")
    if not args or (len(args) == 1 and args[0].lower() == "all"):
        return StopCommand(scope="all")
    return StopCommand(scope="all", error="invalid_arguments")


def _parse_power_command(raw_text: Any) -> PowerCommand | None:
    """Parse ``/pcoff`` and ``/pccancel`` commands (no arguments accepted)."""
    parsed = _parse_slash_command(raw_text, POWER_COMMAND_NAMES)
    if parsed is None:
        return None
    command, mention_missing, args = parsed
    default_action = "request" if command == "/pcoff" else "cancel"
    if mention_missing:
        return PowerCommand(action=default_action, error="invalid_mention")
    if command == "/pccancel":
        if not args:
            return PowerCommand(action="cancel")
        return PowerCommand(action="cancel", error="invalid_arguments")
    if not args:
        return PowerCommand(action="request")
    return PowerCommand(action="request", error="invalid_arguments")


def _control_payload(
    deps: Dependencies,
    *,
    action: str,
    profile: str,
    chat_id: int,
    chat_type: str,
    from_id: int,
    message_id: int,
    message_thread_id: int | None,
    request_id: str | None = None,
    requested_at: int | None = None,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "v": CONTROL_PAYLOAD_VERSION,
        "action": action,
        "request_id": request_id or deps.uuid_factory(),
        "requested_at": int(deps.clock()) if requested_at is None else requested_at,
        "profile": profile,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "from_id": from_id,
        "message_id": message_id,
        "message_thread_id": message_thread_id,
    }
    if ttl_seconds is not None:
        payload["ttl_seconds"] = ttl_seconds
    return payload


def _send_control_payload(deps: Dependencies, payload: dict[str, Any]) -> bool:
    if not deps.control_queue_url:
        logger.warning("control_queue_not_configured action=%s", payload["action"])
        return False
    try:
        deps.sqs_client.send_message(
            QueueUrl=deps.control_queue_url,
            MessageBody=json.dumps(payload, ensure_ascii=False),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        _log_failure("sqs_send_control", exc)
        return False


def _handle_stop_command(
    deps: Dependencies,
    command: StopCommand,
    *,
    profile: str,
    chat_id: int,
    chat_type: str,
    from_id: int,
    message_id: int,
    message_thread_id: int | None,
) -> None:
    """Route a global stop to the control queue without any Tuya call."""
    if command.error is not None:
        _try_send_reply(deps, chat_id, STOP_USAGE_MESSAGE, message_thread_id)
        logger.info("stop_command outcome=rejected reason=%s", command.error)
        return
    if profile != "admin":
        _try_send_reply(deps, chat_id, STOP_ALL_REJECTED_MESSAGE, message_thread_id)
        logger.info("stop_command outcome=rejected reason=not_admin profile=%s", profile)
        return

    payload = _control_payload(
        deps,
        action="stop_all",
        profile=profile,
        chat_id=chat_id,
        chat_type=chat_type,
        from_id=from_id,
        message_id=message_id,
        message_thread_id=message_thread_id,
    )
    if not _send_control_payload(deps, payload):
        _try_send_reply(deps, chat_id, STOP_FAILED_MESSAGE, message_thread_id)
        return
    logger.info("stop_command outcome=enqueued action=stop_all profile=%s", profile)
    _try_send_reply(deps, chat_id, STOP_ALL_REQUESTED_MESSAGE, message_thread_id)


def _handle_help_command(
    deps: Dependencies,
    *,
    profile: str,
    chat_id: int,
    message_thread_id: int | None,
) -> None:
    """``/help`` / ``/ajuda`` / ``/start``: reply with the command list, no LLM, no Tuya."""
    text = HELP_ADMIN_MESSAGE if profile == "admin" else HELP_USER_MESSAGE
    _try_send_reply(deps, chat_id, text, message_thread_id)
    logger.info("help_command outcome=replied profile=%s", profile)


def _handle_power_command(
    deps: Dependencies,
    command: PowerCommand,
    *,
    profile: str,
    chat_id: int,
    chat_type: str,
    from_id: int,
    message_id: int,
    message_thread_id: int | None,
) -> None:
    if command.error is not None:
        _try_send_reply(deps, chat_id, POWER_USAGE_MESSAGE, message_thread_id)
        logger.info(
            "power_command outcome=rejected reason=%s action=%s", command.error, command.action
        )
        return
    if profile != "admin":
        _try_send_reply(deps, chat_id, POWER_ADMIN_ONLY_MESSAGE, message_thread_id)
        logger.info(
            "power_command outcome=rejected reason=not_admin action=%s profile=%s",
            command.action,
            profile,
        )
        return

    context = {
        "profile": profile,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "from_id": from_id,
        "message_id": message_id,
        "message_thread_id": message_thread_id,
    }
    if command.action == "request":
        _handle_pcoff(deps, **context)
    else:
        _handle_pccancel(deps, **context)


def _handle_pcoff(
    deps: Dependencies,
    *,
    profile: str,
    chat_id: int,
    chat_type: str,
    from_id: int,
    message_id: int,
    message_thread_id: int | None,
) -> None:
    """``/pcoff``: enqueue pc_off when the outlet is on.

    Safety comes from the host cancel window (~30s) that ``/pccancel`` aborts.
    Only ``switch_1`` is read here (never turned on or off): when the outlet is
    already OFF the owner is told nothing was scheduled.
    """
    try:
        switch_on = bool(deps.tuya.get_switch_state())
    except Exception as exc:  # noqa: BLE001
        _log_failure("tuya", exc)
        _try_send_reply(deps, chat_id, PC_CHECK_FAILED_MESSAGE, message_thread_id)
        logger.info("power_command outcome=failed reason=tuya_error action=pcoff")
        return
    if not switch_on:
        _try_send_reply(deps, chat_id, PC_ALREADY_OFF_MESSAGE, message_thread_id)
        logger.info("power_command outcome=already_off action=pcoff")
        return

    if deps.power_state_store is None or not deps.control_queue_url:
        _try_send_reply(deps, chat_id, PC_OFF_FAILED_MESSAGE, message_thread_id)
        logger.warning("power_command outcome=failed reason=power_control_unavailable action=pc_off")
        return
    request_id = deps.uuid_factory()
    now = int(deps.clock())
    try:
        state = deps.power_state_store.load()
    except Exception as exc:  # noqa: BLE001
        _log_failure("power_state_load", exc)
        _try_send_reply(deps, chat_id, PC_OFF_FAILED_MESSAGE, message_thread_id)
        logger.info("power_command outcome=failed reason=state_load action=pc_off")
        return

    superseded = list(state.get("superseded_request_ids") or [])
    previous_id = state.get("active_request_id")
    previous_status = state.get("status")
    if (
        isinstance(previous_id, str)
        and previous_id
        and previous_id != request_id
        and previous_status in PENDING_POWER_STATUSES
        and previous_id not in superseded
    ):
        superseded.append(previous_id)

    new_state = {
        "active_request_id": request_id,
        "status": POWER_STATUS_REQUESTED,
        "requested_at": now,
        "cancelled_at": None,
        "updated_at": now,
        "superseded_request_ids": superseded,
    }
    try:
        deps.power_state_store.save(new_state)
    except Exception as exc:  # noqa: BLE001
        _log_failure("power_state_save", exc)
        _try_send_reply(deps, chat_id, PC_OFF_FAILED_MESSAGE, message_thread_id)
        logger.info("power_command outcome=failed reason=state_save action=pc_off")
        return

    payload = _control_payload(
        deps,
        action="pc_off",
        profile=profile,
        chat_id=chat_id,
        chat_type=chat_type,
        from_id=from_id,
        message_id=message_id,
        message_thread_id=message_thread_id,
        request_id=request_id,
        requested_at=now,
        ttl_seconds=POWER_OFF_TTL_SECONDS,
    )
    if not _send_control_payload(deps, payload):
        cancelled_state = dict(new_state)
        cancelled_state.update(
            {
                "status": POWER_STATUS_CANCELLED,
                "cancelled_at": now,
                "updated_at": now,
            }
        )
        try:
            deps.power_state_store.save(cancelled_state)
        except Exception as exc:  # noqa: BLE001
            _log_failure("power_state_save", exc)
        _try_send_reply(deps, chat_id, PC_OFF_FAILED_MESSAGE, message_thread_id)
        logger.info("power_command outcome=failed reason=enqueue action=pc_off")
        return

    logger.info("power_command outcome=enqueued action=pc_off profile=%s", profile)
    _try_send_reply(deps, chat_id, PC_OFF_SCHEDULED_MESSAGE, message_thread_id)


def _handle_pccancel(
    deps: Dependencies,
    *,
    profile: str,
    chat_id: int,
    chat_type: str,
    from_id: int,
    message_id: int,
    message_thread_id: int | None,
) -> None:
    """``/pccancel``: mark the active request cancelled and notify the worker."""
    if deps.power_state_store is None or not deps.control_queue_url:
        _try_send_reply(deps, chat_id, PC_CANCEL_FAILED_MESSAGE, message_thread_id)
        logger.warning(
            "power_command outcome=failed reason=power_control_unavailable action=pc_cancel"
        )
        return
    try:
        state = deps.power_state_store.load()
    except Exception as exc:  # noqa: BLE001
        _log_failure("power_state_load", exc)
        _try_send_reply(deps, chat_id, PC_CANCEL_FAILED_MESSAGE, message_thread_id)
        logger.info("power_command outcome=failed reason=state_load action=pc_cancel")
        return

    now = int(deps.clock())
    active_id = state.get("active_request_id")
    if not isinstance(active_id, str) or not active_id:
        request_id = deps.uuid_factory()
        new_state = {
            "active_request_id": request_id,
            "status": POWER_STATUS_CANCELLED,
            "requested_at": None,
            "cancelled_at": now,
            "updated_at": now,
            "superseded_request_ids": list(state.get("superseded_request_ids") or []),
        }
    else:
        request_id = active_id
        new_state = normalize_power_state(state)
        cancelled_at = new_state.get("cancelled_at")
        if not isinstance(cancelled_at, (int, float)) or isinstance(cancelled_at, bool):
            cancelled_at = now
        new_state.update(
            {
                "active_request_id": request_id,
                "status": POWER_STATUS_CANCELLED,
                "cancelled_at": int(cancelled_at),
                "updated_at": now,
            }
        )
    try:
        deps.power_state_store.save(new_state)
    except Exception as exc:  # noqa: BLE001
        _log_failure("power_state_save", exc)
        _try_send_reply(deps, chat_id, PC_CANCEL_FAILED_MESSAGE, message_thread_id)
        logger.info("power_command outcome=failed reason=state_save action=pc_cancel")
        return

    payload = _control_payload(
        deps,
        action="pc_cancel",
        profile=profile,
        chat_id=chat_id,
        chat_type=chat_type,
        from_id=from_id,
        message_id=message_id,
        message_thread_id=message_thread_id,
        request_id=request_id,
        requested_at=now,
    )
    if not _send_control_payload(deps, payload):
        _try_send_reply(deps, chat_id, PC_CANCEL_FAILED_MESSAGE, message_thread_id)
        logger.info("power_command outcome=failed reason=enqueue action=pc_cancel")
        return

    logger.info("power_command outcome=enqueued action=pc_cancel profile=%s", profile)
    _try_send_reply(deps, chat_id, PC_CANCELLED_MESSAGE, message_thread_id)


def _try_send_reply(
    deps: Dependencies,
    chat_id: int,
    text: str,
    message_thread_id: int | None,
) -> None:
    try:
        _send_telegram_message(deps, chat_id, text, message_thread_id)
        logger.info("command_reply_sent")
    except Exception as exc:  # noqa: BLE001
        _log_failure("telegram_send_message", exc)


# --- Authenticated power routes (Bearer token from /harpy-bot/power-api-token) ---


def _handle_power_request(event: dict[str, Any], path: str) -> dict[str, Any]:
    if _http_method(event) != "POST":
        return _json_response(
            405,
            {"ok": False, "error": "method_not_allowed"},
            headers={"Allow": "POST"},
        )
    deps = get_dependencies()
    authorized, status = _authorize_power_request(deps, event)
    if not authorized:
        error = "power_api_unavailable" if status == 503 else "unauthorized"
        return _json_response(status, {"ok": False, "error": error})
    normalized_path = _normalize_path(path)
    if normalized_path == POWER_SCHEDULE_OFF_PATH:
        return _handle_power_schedule_off(deps, event)
    if normalized_path == POWER_CANCEL_OFF_PATH:
        return _handle_power_cancel_off(deps, event)
    return _json_response(404, {"ok": False, "error": "not_found"})


def _authorize_power_request(
    deps: Dependencies, event: dict[str, Any]
) -> tuple[bool, int]:
    token = _bearer_token(event)
    if not token or deps.power_api_token_provider is None:
        logger.warning("power_api_auth_rejected")
        return False, 401
    try:
        expected = deps.power_api_token_provider.get()
    except Exception as exc:  # noqa: BLE001
        _log_failure("load_power_api_token", exc)
        return False, 503
    if not isinstance(expected, str) or not expected:
        logger.warning("power_api_token_misconfigured")
        return False, 503
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        logger.warning("power_api_auth_rejected")
        return False, 401
    return True, 200


def _handle_power_schedule_off(
    deps: Dependencies, event: dict[str, Any]
) -> dict[str, Any]:
    body = _parse_json_object(event)
    if body is None:
        return _json_response(400, {"ok": False, "error": "invalid_json"})
    request_id = canonical_uuid(body.get("request_id"))
    if request_id is None:
        return _json_response(400, {"ok": False, "error": "invalid_request_id"})
    delay_seconds = body.get("delay_seconds", DEFAULT_POWER_OFF_DELAY_SECONDS)
    if (
        not _is_int(delay_seconds)
        or delay_seconds < 1
        or delay_seconds > MAX_POWER_OFF_DELAY_SECONDS
    ):
        return _json_response(400, {"ok": False, "error": "invalid_delay_seconds"})
    if deps.power_state_store is None or not deps.power_delay_queue_url:
        logger.error("power_schedule_off_failed reason=power_control_unavailable")
        return _json_response(503, {"ok": False, "error": "power_control_unavailable"})
    try:
        state = deps.power_state_store.load()
    except Exception as exc:  # noqa: BLE001
        _log_failure("power_state_load", exc)
        return _json_response(500, {"ok": False, "error": "state_unavailable"})

    superseded = state.get("superseded_request_ids") or []
    if request_id in superseded:
        logger.info("power_schedule_off outcome=rejected reason=request_superseded")
        return _json_response(409, {"ok": False, "error": "request_superseded"})
    active_id = state.get("active_request_id")
    status = state.get("status")
    if not active_id:
        if status == POWER_STATUS_CANCELLED:
            logger.info("power_schedule_off outcome=rejected reason=request_cancelled")
            return _json_response(409, {"ok": False, "error": "request_cancelled"})
        logger.info("power_schedule_off outcome=rejected reason=no_active_request")
        return _json_response(409, {"ok": False, "error": "no_active_request"})
    if active_id != request_id:
        logger.info("power_schedule_off outcome=rejected reason=request_mismatch")
        return _json_response(409, {"ok": False, "error": "request_mismatch"})
    if status == POWER_STATUS_CANCELLED:
        logger.info("power_schedule_off outcome=rejected reason=request_cancelled")
        return _json_response(409, {"ok": False, "error": "request_cancelled"})
    if status == POWER_STATUS_COMPLETED:
        logger.info("power_schedule_off outcome=rejected reason=request_completed")
        return _json_response(409, {"ok": False, "error": "request_completed"})
    if status == POWER_STATUS_SCHEDULED:
        logger.info("power_schedule_off outcome=already_scheduled request_id=%s", request_id)
        return _json_response(
            200,
            {
                "ok": True,
                "status": POWER_STATUS_SCHEDULED,
                "request_id": request_id,
                "already_scheduled": True,
            },
        )
    if status not in (POWER_STATUS_REQUESTED, None):
        logger.info("power_schedule_off outcome=rejected reason=invalid_state status=%s", status)
        return _json_response(409, {"ok": False, "error": "invalid_state"})

    now = int(deps.clock())
    scheduled_state = normalize_power_state(state)
    scheduled_state.update(
        {
            "active_request_id": request_id,
            "status": POWER_STATUS_SCHEDULED,
            "updated_at": now,
        }
    )
    try:
        deps.power_state_store.save(scheduled_state)
    except Exception as exc:  # noqa: BLE001
        _log_failure("power_state_save", exc)
        return _json_response(500, {"ok": False, "error": "state_unavailable"})

    delay_payload = {
        "v": POWER_DELAY_PAYLOAD_VERSION,
        "action": SWITCH_OFF_ACTION,
        "request_id": request_id,
        "delay_seconds": delay_seconds,
        "scheduled_at": now + delay_seconds,
    }
    try:
        deps.sqs_client.send_message(
            QueueUrl=deps.power_delay_queue_url,
            MessageBody=json.dumps(delay_payload, ensure_ascii=False),
            DelaySeconds=delay_seconds,
        )
    except Exception as exc:  # noqa: BLE001
        _log_failure("sqs_send_power_schedule", exc)
        revert_state = dict(scheduled_state)
        revert_state.update({"status": POWER_STATUS_REQUESTED, "updated_at": now})
        try:
            deps.power_state_store.save(revert_state)
        except Exception as revert_exc:  # noqa: BLE001
            _log_failure("power_state_save", revert_exc)
        return _json_response(500, {"ok": False, "error": "enqueue_failed"})

    logger.info(
        "power_schedule_off outcome=scheduled request_id=%s delay_seconds=%s",
        request_id,
        delay_seconds,
    )
    return _json_response(
        200,
        {
            "ok": True,
            "status": POWER_STATUS_SCHEDULED,
            "request_id": request_id,
            "delay_seconds": delay_seconds,
        },
    )


def _handle_power_cancel_off(
    deps: Dependencies, event: dict[str, Any]
) -> dict[str, Any]:
    body = _parse_json_object(event)
    if body is None:
        return _json_response(400, {"ok": False, "error": "invalid_json"})
    request_id = canonical_uuid(body.get("request_id"))
    if request_id is None:
        return _json_response(400, {"ok": False, "error": "invalid_request_id"})
    if deps.power_state_store is None:
        logger.error("power_cancel_off_failed reason=power_control_unavailable")
        return _json_response(503, {"ok": False, "error": "power_control_unavailable"})
    try:
        state = deps.power_state_store.load()
    except Exception as exc:  # noqa: BLE001
        _log_failure("power_state_load", exc)
        return _json_response(500, {"ok": False, "error": "state_unavailable"})

    active_id = state.get("active_request_id")
    status = state.get("status")
    if not active_id or active_id != request_id:
        logger.info("power_cancel_off outcome=rejected reason=request_mismatch")
        return _json_response(409, {"ok": False, "error": "request_mismatch"})
    if status == POWER_STATUS_COMPLETED:
        logger.info("power_cancel_off outcome=rejected reason=request_completed")
        return _json_response(409, {"ok": False, "error": "request_completed"})

    now = int(deps.clock())
    updated = normalize_power_state(state)
    cancelled_at = updated.get("cancelled_at")
    if not isinstance(cancelled_at, (int, float)) or isinstance(cancelled_at, bool):
        cancelled_at = now
    updated.update(
        {
            "status": POWER_STATUS_CANCELLED,
            "cancelled_at": int(cancelled_at),
            "updated_at": now,
        }
    )
    try:
        deps.power_state_store.save(updated)
    except Exception as exc:  # noqa: BLE001
        _log_failure("power_state_save", exc)
        return _json_response(500, {"ok": False, "error": "state_unavailable"})

    logger.info("power_cancel_off outcome=cancelled request_id=%s", request_id)
    return _json_response(
        200,
        {"ok": True, "status": POWER_STATUS_CANCELLED, "request_id": request_id},
    )


def _send_telegram_message(
    deps: Dependencies,
    chat_id: int,
    text: str,
    message_thread_id: int | None = None,
) -> None:
    url = f"{deps.telegram_api_base.rstrip('/')}/bot{deps.bot_token}/sendMessage"
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with deps.urlopen(request, timeout=TELEGRAM_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", 200)
            response.read()
    except urllib.error.HTTPError as exc:
        raise TelegramError("telegram_http_error", status_code=exc.code) from None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise TelegramError("telegram_network_error") from exc

    if status != 200:
        raise TelegramError("telegram_unexpected_status", status_code=status)


def _json_response(
    status_code: int,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    response_headers = {"Content-Type": "application/json"}
    if headers:
        response_headers.update(headers)
    return {
        "statusCode": status_code,
        "headers": response_headers,
        "body": json.dumps(payload),
    }


def _http_method(event: dict[str, Any]) -> str:
    request_context = event.get("requestContext")
    if isinstance(request_context, dict):
        http = request_context.get("http")
        if isinstance(http, dict) and isinstance(http.get("method"), str):
            return http["method"].upper()
        if isinstance(request_context.get("httpMethod"), str):
            return request_context["httpMethod"].upper()
    return ""


def _header(event: dict[str, Any], name: str) -> str | None:
    headers = event.get("headers")
    if not isinstance(headers, dict):
        return None
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target and isinstance(value, str):
            return value
    return None


def _request_path(event: dict[str, Any]) -> str:
    raw_path = event.get("rawPath")
    if isinstance(raw_path, str) and raw_path:
        return raw_path
    request_context = event.get("requestContext")
    if isinstance(request_context, dict):
        http = request_context.get("http")
        if isinstance(http, dict) and isinstance(http.get("path"), str):
            return http["path"]
    return ""


def _normalize_path(path: str) -> str:
    stripped = path.split("?", 1)[0].rstrip("/")
    return stripped or "/"


def _is_power_path(path: str) -> bool:
    normalized = _normalize_path(path)
    return normalized == "/power" or normalized.startswith("/power/")


def _bearer_token(event: dict[str, Any]) -> str | None:
    """Extract only an ``Authorization: Bearer <token>`` credential."""
    header = _header(event, AUTHORIZATION_HEADER)
    if not isinstance(header, str):
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _parse_json_object(event: dict[str, Any]) -> dict[str, Any] | None:
    raw_body = event.get("body")
    if not isinstance(raw_body, str) or not raw_body:
        return None
    if event.get("isBase64Encoded") is True:
        try:
            raw_body = base64.b64decode(raw_body).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            logger.warning("invalid_base64_body")
            return None
    try:
        data = json.loads(raw_body)
    except json.JSONDecodeError:
        logger.warning("invalid_json_body")
        return None
    return data if isinstance(data, dict) else None


def _parse_update(event: dict[str, Any]) -> dict[str, Any] | None:
    return _parse_json_object(event)


def _extract_from_id(message: dict[str, Any]) -> int | None:
    sender = message.get("from")
    if not isinstance(sender, dict):
        return None
    user_id = sender.get("id")
    return user_id if _is_int(user_id) else None


def _extract_text(message: dict[str, Any]) -> str:
    """Return ``message.text`` or the ``message.caption`` used by photos/documents."""
    raw_text = message.get("text")
    if isinstance(raw_text, str):
        return raw_text
    raw_caption = message.get("caption")
    return raw_caption if isinstance(raw_caption, str) else ""


def _extract_attachments(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Return metadata for photos and supported documents in the message.

    Photos keep their historical shape. Documents add the optional ``category``
    (``image``, ``text`` or ``office``) and, when known, the lowercased
    ``extension``. The Lambda never downloads files or inspects their bytes.
    """
    attachments: list[dict[str, Any]] = []

    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        best = _largest_photo(photos)
        if best is not None:
            attachment: dict[str, Any] = {"kind": "photo", "file_id": best["file_id"]}
            unique_id = best.get("file_unique_id")
            if isinstance(unique_id, str) and unique_id:
                attachment["file_unique_id"] = unique_id
            for key in ("width", "height", "file_size"):
                value = best.get(key)
                if _is_int(value):
                    attachment[key] = value
            attachments.append(attachment)

    document = message.get("document")
    if isinstance(document, dict):
        file_id = document.get("file_id")
        classified = _classify_document(document)
        if isinstance(file_id, str) and file_id and classified is not None:
            category, extension = classified
            attachment = {"kind": "document", "file_id": file_id}
            mime_type = document.get("mime_type")
            if isinstance(mime_type, str) and mime_type:
                attachment["mime_type"] = mime_type
            unique_id = document.get("file_unique_id")
            if isinstance(unique_id, str) and unique_id:
                attachment["file_unique_id"] = unique_id
            file_name = _sanitize_attachment_filename(document.get("file_name"))
            if file_name:
                attachment["file_name"] = file_name
            size = document.get("file_size")
            if _is_int(size):
                attachment["file_size"] = size
            attachment["category"] = category
            if extension:
                attachment["extension"] = extension
            attachments.append(attachment)

    return attachments[:MAX_ATTACHMENTS]


def _classify_document(document: dict[str, Any]) -> tuple[str, str] | None:
    """Return ``(category, extension)`` for a supported document, else ``None``.

    The lowercased file name extension decides first. Image documents keep the
    historical rule (``mime_type`` starting with ``image/``). Only when the file
    name is missing or has no extension is ``mime_type`` used as a fallback.
    Legacy ``.doc`` files are intentionally not supported.
    """
    extension = _filename_extension(document.get("file_name"))
    mime_type = document.get("mime_type")
    is_image_mime = isinstance(mime_type, str) and mime_type.lower().startswith(
        IMAGE_MIME_PREFIX
    )

    if extension in TEXT_DOCUMENT_EXTENSIONS:
        return ATTACHMENT_CATEGORY_TEXT, extension
    if extension in OFFICE_DOCUMENT_EXTENSIONS:
        return ATTACHMENT_CATEGORY_OFFICE, extension
    if is_image_mime:
        return ATTACHMENT_CATEGORY_IMAGE, extension
    if extension:
        return None

    normalized_mime = _normalized_mime_type(mime_type)
    if normalized_mime.startswith("text/") or normalized_mime in TEXT_DOCUMENT_MIME_TYPES:
        return ATTACHMENT_CATEGORY_TEXT, ""
    if normalized_mime in OFFICE_DOCUMENT_MIME_TYPES:
        return ATTACHMENT_CATEGORY_OFFICE, ""
    return None


def _filename_extension(raw_name: Any) -> str:
    """Return the lowercased extension (with dot) of a file name, or ``""``.

    Dotfiles such as ``.md`` and names ending with a dot have no extension.
    """
    if not isinstance(raw_name, str):
        return ""
    name = raw_name.strip().replace("\\", "/").rsplit("/", 1)[-1]
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return ""
    extension = name[dot:].lower()
    if any(ch.isspace() for ch in extension):
        return ""
    return extension


def _normalized_mime_type(mime_type: Any) -> str:
    """Return the lowercased MIME type without parameters (``; charset=...``)."""
    if not isinstance(mime_type, str):
        return ""
    return mime_type.split(";", 1)[0].strip().lower()


def _sanitize_attachment_filename(raw_name: Any) -> str:
    """Clean a document file name the same way ``_media_label`` does (cap 200 chars)."""
    if not isinstance(raw_name, str):
        return ""
    cleaned = "".join(
        ch if ch >= " " and ch not in "[]\x7f" else " " for ch in raw_name
    )
    name = " ".join(cleaned.split())
    if len(name) > MAX_ATTACHMENT_FILENAME_CHARS:
        name = name[: MAX_ATTACHMENT_FILENAME_CHARS - 1] + REPLY_TRUNCATION_SUFFIX
    return name


def _non_negative_int(value: Any) -> int:
    return value if _is_int(value) and value > 0 else 0


def _largest_photo(photos: list[Any]) -> dict[str, Any] | None:
    """Pick the highest-resolution PhotoSize of a ``message.photo`` array."""
    candidates = [
        item
        for item in photos
        if isinstance(item, dict) and isinstance(item.get("file_id"), str) and item["file_id"]
    ]
    if not candidates:
        return None

    def _area(item: dict[str, Any]) -> tuple[int, int]:
        area = _non_negative_int(item.get("width")) * _non_negative_int(item.get("height"))
        return area, _non_negative_int(item.get("file_size"))

    return max(candidates, key=_area)


def _extract_reply_context(message: dict[str, Any]) -> dict[str, Any] | None:
    """Extract strictly one level of reply context from ``reply_to_message``.

    Only the directly replied message is considered (never a nested
    ``reply_to_message`` or ``external_reply``). Forum topic anchors and
    service messages without conversation content are ignored.
    """
    reply = message.get("reply_to_message")
    if not isinstance(reply, dict):
        return None
    if _is_forum_service_message(reply):
        return None
    reply_message_id = reply.get("message_id")
    if not _is_int(reply_message_id) or reply_message_id <= 0:
        return None

    sender = reply.get("from")
    from_is_bot = isinstance(sender, dict) and sender.get("is_bot") is True
    quote_text = _quoted_text(message)
    reply_text = _non_blank_str(reply.get("text"))
    caption_text = _non_blank_str(reply.get("caption"))
    media = _reply_media_indicator(reply)

    if quote_text:
        source, content = "quote", quote_text
    elif reply_text:
        source, content = "text", reply_text
    elif caption_text:
        source, content = "caption", caption_text
    elif media:
        source, content = "media", ""
    else:
        # Service messages without conversation content (for example the forum
        # topic root/anchor or forum_topic_edited/closed) produce no reply_to.
        return None

    reply_context: dict[str, Any] = {
        "message_id": reply_message_id,
        "from_is_bot": from_is_bot,
        "source": source,
        "text": _truncate_reply_text(content),
    }
    if media:
        reply_context["media"] = media
    return reply_context


def _is_forum_service_message(reply: dict[str, Any]) -> bool:
    """Return True for the root ``forum_topic_created`` service message."""
    return reply.get("forum_topic_created") is not None


def _quoted_text(message: dict[str, Any]) -> str:
    quote = message.get("quote")
    if not isinstance(quote, dict):
        return ""
    return _non_blank_str(quote.get("text"))


def _non_blank_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _reply_media_indicator(reply: dict[str, Any]) -> str:
    """Return short text indicators for media in the replied message."""
    indicators: list[str] = []
    photos = reply.get("photo")
    if isinstance(photos, list) and any(
        isinstance(item, dict) and isinstance(item.get("file_id"), str) and item["file_id"]
        for item in photos
    ):
        indicators.append("[foto]")
    document = reply.get("document")
    if isinstance(document, dict):
        indicators.append(_media_label("documento", document.get("file_name")))
    audio = reply.get("audio")
    if isinstance(audio, dict):
        indicators.append(_media_label("áudio", audio.get("file_name")))
    if isinstance(reply.get("voice"), dict):
        indicators.append("[voz]")
    video = reply.get("video")
    if isinstance(video, dict):
        indicators.append(_media_label("vídeo", video.get("file_name")))
    animation = reply.get("animation")
    if isinstance(animation, dict):
        indicators.append(_media_label("animação", animation.get("file_name")))
    if isinstance(reply.get("video_note"), dict):
        indicators.append("[vídeo mensagem]")
    if isinstance(reply.get("sticker"), dict):
        indicators.append("[sticker]")
    return " ".join(indicators)


def _media_label(kind: str, raw_name: Any) -> str:
    if isinstance(raw_name, str):
        cleaned = "".join(
            ch if ch >= " " and ch not in "[]\x7f" else " " for ch in raw_name
        )
        name = " ".join(cleaned.split())
        if len(name) > MAX_REPLY_MEDIA_FILENAME_CHARS:
            name = name[: MAX_REPLY_MEDIA_FILENAME_CHARS - 1] + REPLY_TRUNCATION_SUFFIX
    else:
        name = ""
    return f"[{kind}: {name}]" if name else f"[{kind}]"


def _truncate_reply_text(text: str) -> str:
    if len(text) <= MAX_REPLY_TEXT_CHARS:
        return text
    return text[: MAX_REPLY_TEXT_CHARS - 1] + REPLY_TRUNCATION_SUFFIX


def _extract_message_thread_id(message: dict[str, Any]) -> tuple[bool, int | None]:
    """Return ``(is_valid, message_thread_id)`` for the optional forum topic id."""
    raw = message.get("message_thread_id")
    if raw is None:
        return True, None
    if _is_int(raw) and raw > 0:
        return True, raw
    return False, None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_optional_chat_id(raw: str | None) -> int | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        logger.warning("invalid_partner_chat_id_config")
        return None


def _optional_value(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip()
    return value or None


def _exception_status_code(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if _is_int(status):
        return status
    code = getattr(exc, "code", None)
    if _is_int(code):
        return code
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        metadata = response.get("ResponseMetadata")
        if isinstance(metadata, dict) and _is_int(metadata.get("HTTPStatusCode")):
            return metadata["HTTPStatusCode"]
    return None


def _log_failure(action: str, exc: BaseException) -> None:
    # Exception type and status code only: never log message, payload, token or secret.
    logger.error(
        "harpy_bot_error action=%s exception_type=%s status_code=%s",
        action,
        type(exc).__name__,
        _exception_status_code(exc),
    )
