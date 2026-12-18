"""Lambda webhook do HarpyBot.

Fluxo: Telegram -> Function URL -> Lambda.
1. Valida o header X-Telegram-Bot-Api-Secret-Token contra o segredo no SSM.
2. Processa apenas updates com message.text de usuários na allowlist do SSM.
3. Liga o PC via Tuya Cloud API se o switch_1 estiver desligado (e avisa no Telegram).
4. Enfileira o payload versionado no SQS.

Privacidade: nunca loga texto de mensagem, tokens ou secrets. Logs contêm apenas
o tipo da exceção e o status code.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Callable

import boto3

from tuya_client import DEFAULT_TUYA_BASE_URL, TuyaClient
from users_store import ALLOWED_USERS_CACHE_TTL_SECONDS, CachedParameter, UsersStore

logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL") or "INFO")

SECRET_HEADER = "x-telegram-bot-api-secret-token"
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
PAYLOAD_VERSION = 1
TELEGRAM_TIMEOUT_SECONDS = 5
POWER_ON_MESSAGE = "Ligando o PC, aguarde cerca de 30 segundos."


class TelegramError(Exception):
    """Falha ao chamar a API do Telegram (sem token/URL na mensagem)."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class Dependencies:
    """Dependências externas da Lambda, injetáveis nos testes."""

    def __init__(
        self,
        *,
        users_store: Any,
        webhook_secret_provider: Any,
        tuya: Any,
        sqs_client: Any,
        queue_url: str,
        bot_token: str,
        telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.users_store = users_store
        self.webhook_secret_provider = webhook_secret_provider
        self.tuya = tuya
        self.sqs_client = sqs_client
        self.queue_url = queue_url
        self.bot_token = bot_token
        self.telegram_api_base = telegram_api_base
        self.urlopen = urlopen


_dependencies: Dependencies | None = None


def _build_dependencies() -> Dependencies:
    ssm_client = boto3.client("ssm")
    return Dependencies(
        users_store=UsersStore(ssm_client, os.environ["ALLOWED_USERS_PARAM"]),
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
        telegram_api_base=os.environ.get("TELEGRAM_API_BASE") or DEFAULT_TELEGRAM_API_BASE,
    )


def get_dependencies() -> Dependencies:
    global _dependencies
    if _dependencies is None:
        _dependencies = _build_dependencies()
    return _dependencies


def set_dependencies(dependencies: Dependencies | None) -> None:
    """Permite injetar dependências fakes nos testes."""
    global _dependencies
    _dependencies = dependencies


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    try:
        return _handle(event)
    except Exception as exc:  # noqa: BLE001 - nunca deixar exceção escapar para o Telegram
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

    text = message.get("text")
    if not isinstance(text, str):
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

    try:
        profile = deps.users_store.resolve_profile(from_id, chat_type)
    except Exception as exc:  # noqa: BLE001
        _log_failure("load_allowed_users", exc)
        return _json_response(200, {"ok": True})

    if profile is None:
        logger.info("ignored_unauthorized_user")
        return _json_response(200, {"ok": True})

    # O aviso de ligar o PC é best-effort: falhas na Tuya/Telegram não impedem o enfileiramento.
    _ensure_pc_awake(deps, chat_id)

    payload = {
        "v": PAYLOAD_VERSION,
        "profile": profile,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "from_id": from_id,
        "message_id": message_id,
        "text": text,
        "raw_update": update,
    }
    try:
        deps.sqs_client.send_message(
            QueueUrl=deps.queue_url,
            MessageBody=json.dumps(payload, ensure_ascii=False),
        )
        logger.info("message_enqueued")
    except Exception as exc:  # noqa: BLE001
        _log_failure("sqs_send_message", exc)

    return _json_response(200, {"ok": True})


def _ensure_pc_awake(deps: Dependencies, chat_id: int) -> None:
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
        _send_telegram_message(deps, chat_id, POWER_ON_MESSAGE)
        logger.info("telegram_power_on_notice_sent")
    except Exception as exc:  # noqa: BLE001
        _log_failure("telegram_send_message", exc)


def _send_telegram_message(deps: Dependencies, chat_id: int, text: str) -> None:
    url = f"{deps.telegram_api_base.rstrip('/')}/bot{deps.bot_token}/sendMessage"
    body = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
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


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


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
    # Apenas tipo da exceção e status code: nunca logar mensagem, payload, token ou secret.
    logger.error(
        "harpy_bot_error action=%s exception_type=%s status_code=%s",
        action,
        type(exc).__name__,
        _exception_status_code(exc),
    )
