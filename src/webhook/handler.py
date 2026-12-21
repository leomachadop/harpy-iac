"""HarpyBot webhook Lambda.

Flow: Telegram -> Function URL -> Lambda.
1. Validates the X-Telegram-Bot-Api-Secret-Token header against the secret in SSM.
2. Processes updates with message.text, a caption or image attachments (photos and
   image documents) from users in the SSM allowlist.
3. Powers on the PC via the Tuya Cloud API if switch_1 is off (and notifies on Telegram).
4. Enqueues the versioned payload in SQS.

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
from dataclasses import dataclass
from typing import Any, Callable

import boto3

from tuya_client import DEFAULT_TUYA_BASE_URL, TuyaClient
from users_store import ALLOWED_USERS_CACHE_TTL_SECONDS, CachedParameter, UsersStore

logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL") or "INFO")

SECRET_HEADER = "x-telegram-bot-api-secret-token"
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
PAYLOAD_VERSION = 1
CONTROL_PAYLOAD_VERSION = 1
TELEGRAM_TIMEOUT_SECONDS = 5
POWER_ON_MESSAGE = "Turning the PC on, please wait about 30 seconds."
STOP_REQUESTED_MESSAGE = "Stop requested - I will interrupt the running task."
STOP_ALL_REQUESTED_MESSAGE = "Stop requested for all running tasks."
NOTHING_RUNNING_MESSAGE = "Nothing is running right now."
STOP_ALL_REJECTED_MESSAGE = "Only the admin profile can stop all running tasks."
STOP_USAGE_MESSAGE = "Usage: /stop [all] (or /cancel [all])"
STOP_FAILED_MESSAGE = "Could not request stop right now. Please try again."
STOP_COMMAND_NAMES = frozenset({"/stop", "/cancel"})
MAX_ATTACHMENTS = 10
IMAGE_MIME_PREFIX = "image/"
MAX_REPLY_TEXT_CHARS = 800
MAX_REPLY_MEDIA_FILENAME_CHARS = 80
REPLY_TRUNCATION_SUFFIX = "…"


@dataclass(frozen=True)
class StopCommand:
    """Parsed ``/stop`` (or ``/cancel``) command."""

    scope: str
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
        telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.users_store = users_store
        self.webhook_secret_provider = webhook_secret_provider
        self.tuya = tuya
        self.sqs_client = sqs_client
        self.queue_url = queue_url
        self.control_queue_url = control_queue_url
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
    if stop_command is not None and deps.control_queue_url:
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


def _parse_stop_command(raw_text: Any) -> StopCommand | None:
    """Parse ``/stop`` / ``/cancel`` commands; return None for regular messages."""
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
    if command.lower() not in STOP_COMMAND_NAMES:
        return None
    if at_sign and not mention:
        return StopCommand(scope="topic", error="invalid_mention")
    args = parts[1:]
    if not args:
        return StopCommand(scope="topic")
    if len(args) == 1 and args[0].lower() == "all":
        return StopCommand(scope="all")
    return StopCommand(scope="topic", error="invalid_arguments")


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
    """Route a stop command to the control queue and acknowledge it in the topic."""
    if command.error is not None:
        _try_send_stop_reply(deps, chat_id, STOP_USAGE_MESSAGE, message_thread_id)
        logger.info("stop_command outcome=rejected reason=%s", command.error)
        return
    if command.scope == "all" and profile != "admin":
        _try_send_stop_reply(deps, chat_id, STOP_ALL_REJECTED_MESSAGE, message_thread_id)
        logger.info("stop_command outcome=rejected reason=not_admin profile=%s", profile)
        return

    switch_on = _read_switch_state(deps)
    if switch_on is False:
        _try_send_stop_reply(deps, chat_id, NOTHING_RUNNING_MESSAGE, message_thread_id)
        logger.info("stop_command outcome=nothing_running reason=pc_off profile=%s", profile)
        return

    payload = {
        "v": CONTROL_PAYLOAD_VERSION,
        "command": "stop",
        "scope": command.scope,
        "profile": profile,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "from_id": from_id,
        "message_id": message_id,
        "message_thread_id": message_thread_id,
        "requested_at": int(time.time()),
    }
    try:
        deps.sqs_client.send_message(
            QueueUrl=deps.control_queue_url,
            MessageBody=json.dumps(payload, ensure_ascii=False),
        )
        logger.info(
            "stop_command outcome=enqueued scope=%s profile=%s", command.scope, profile
        )
    except Exception as exc:  # noqa: BLE001
        _log_failure("sqs_send_control", exc)
        _try_send_stop_reply(deps, chat_id, STOP_FAILED_MESSAGE, message_thread_id)
        return

    ack_text = (
        STOP_ALL_REQUESTED_MESSAGE if command.scope == "all" else STOP_REQUESTED_MESSAGE
    )
    _try_send_stop_reply(deps, chat_id, ack_text, message_thread_id)


def _read_switch_state(deps: Dependencies) -> bool | None:
    """Read-only Tuya switch check; None when the state cannot be determined."""
    try:
        return bool(deps.tuya.get_switch_state())
    except Exception as exc:  # noqa: BLE001
        _log_failure("tuya", exc)
        return None


def _try_send_stop_reply(
    deps: Dependencies,
    chat_id: int,
    text: str,
    message_thread_id: int | None,
) -> None:
    try:
        _send_telegram_message(deps, chat_id, text, message_thread_id)
        logger.info("stop_command_reply_sent")
    except Exception as exc:  # noqa: BLE001
        _log_failure("telegram_send_message", exc)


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


def _json_response(status_code: int, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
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


def _parse_update(event: dict[str, Any]) -> dict[str, Any] | None:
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
        update = json.loads(raw_body)
    except json.JSONDecodeError:
        logger.warning("invalid_json_body")
        return None
    return update if isinstance(update, dict) else None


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
    """Return metadata for photos and image documents in the message."""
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
        mime_type = document.get("mime_type")
        if (
            isinstance(file_id, str)
            and file_id
            and isinstance(mime_type, str)
            and mime_type.lower().startswith(IMAGE_MIME_PREFIX)
        ):
            attachment = {
                "kind": "document",
                "file_id": file_id,
                "mime_type": mime_type,
            }
            for key in ("file_unique_id", "file_name"):
                value = document.get(key)
                if isinstance(value, str) and value:
                    attachment[key] = value
            size = document.get("file_size")
            if _is_int(size):
                attachment["file_size"] = size
            attachments.append(attachment)

    return attachments[:MAX_ATTACHMENTS]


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
