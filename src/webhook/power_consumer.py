"""Delayed Tuya power-cut consumer Lambda.

Triggered by the dedicated SQS queue ``harpy-bot-power-delay-queue`` (never the
control queue). The webhook Lambda's ``POST /power/schedule-off`` route stores
``status: "scheduled"`` and sends a delayed ``switch_off`` message. Right before
sending ``switch_1 = false`` this consumer re-reads the power state from SSM and
aborts when the request was cancelled, superseded or is no longer scheduled.

Privacy: logs carry only structured outcome labels, reason codes, exception
types and HTTP/Tuya status codes. The Bearer token and Tuya credentials are
never logged.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable

import boto3

from power_store import (
    POWER_STATUS_COMPLETED,
    POWER_STATUS_SCHEDULED,
    PowerStateStore,
    canonical_uuid,
)
from tuya_client import DEFAULT_TUYA_BASE_URL, TuyaClient

logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL") or "INFO")

CONSUME_PAYLOAD_VERSION = 1
SWITCH_OFF_ACTION = "switch_off"


class PowerConsumerDependencies:
    """External consumer dependencies, injectable for tests."""

    def __init__(
        self,
        *,
        state_store: PowerStateStore,
        tuya: Any,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_store = state_store
        self.tuya = tuya
        self.clock = clock


_dependencies: PowerConsumerDependencies | None = None


def _build_dependencies() -> PowerConsumerDependencies:
    ssm_client = boto3.client("ssm")
    return PowerConsumerDependencies(
        state_store=PowerStateStore(ssm_client, os.environ["POWER_STATE_PARAM"]),
        tuya=TuyaClient(
            client_id=os.environ["TUYA_CLIENT_ID"],
            client_secret=os.environ["TUYA_CLIENT_SECRET"],
            device_id=os.environ["TUYA_DEVICE_ID"],
            base_url=os.environ.get("TUYA_BASE_URL") or DEFAULT_TUYA_BASE_URL,
        ),
    )


def get_dependencies() -> PowerConsumerDependencies:
    global _dependencies
    if _dependencies is None:
        _dependencies = _build_dependencies()
    return _dependencies


def set_dependencies(dependencies: PowerConsumerDependencies | None) -> None:
    """Allows injecting fake dependencies in tests."""
    global _dependencies
    _dependencies = dependencies


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    deps = get_dependencies()
    records = event.get("Records") if isinstance(event, dict) else None
    if not isinstance(records, list) or not records:
        logger.warning("power_consumer_event_invalid action=discard")
        return {"ok": True}
    for record in records:
        _handle_record(deps, record)
    return {"ok": True}


def _handle_record(deps: PowerConsumerDependencies, record: Any) -> None:
    raw_body = record.get("body") if isinstance(record, dict) else None
    data: Any = None
    if isinstance(raw_body, str):
        try:
            data = json.loads(raw_body)
        except (ValueError, TypeError):
            data = None
    if not isinstance(data, dict):
        logger.warning("power_consumer_payload_invalid reason=invalid_json action=discard")
        return

    if data.get("action") != SWITCH_OFF_ACTION:
        logger.warning("power_consumer_unknown_action action=discard")
        return

    version = data.get("v")
    if isinstance(version, bool) or version != CONSUME_PAYLOAD_VERSION:
        logger.warning("power_consumer_payload_invalid reason=unsupported_version action=discard")
        return

    request_id = canonical_uuid(data.get("request_id"))
    if request_id is None:
        logger.warning("power_consumer_payload_invalid reason=invalid_request_id action=discard")
        return

    try:
        state = deps.state_store.load()
    except Exception as exc:  # noqa: BLE001 - retry the SQS message on transient SSM errors
        logger.error(
            "power_switch_off_failed stage=state_load request_id=%s exception_type=%s status_code=%s",
            request_id,
            type(exc).__name__,
            _status_code(exc),
        )
        raise

    active_request_id = state.get("active_request_id")
    status = state.get("status")
    if active_request_id != request_id:
        logger.info(
            "power_switch_off_aborted request_id=%s reason=request_mismatch status=%s",
            request_id,
            status,
        )
        return
    if status == "cancelled":
        logger.info("power_switch_off_aborted request_id=%s reason=cancelled", request_id)
        return
    if status != POWER_STATUS_SCHEDULED:
        logger.info(
            "power_switch_off_aborted request_id=%s reason=not_scheduled status=%s",
            request_id,
            status,
        )
        return

    try:
        deps.tuya.turn_off()
    except Exception as exc:  # noqa: BLE001 - let SQS redeliver when Tuya is unavailable
        logger.error(
            "power_switch_off_failed stage=tuya request_id=%s exception_type=%s status_code=%s",
            request_id,
            type(exc).__name__,
            _status_code(exc),
        )
        raise

    updated = dict(state)
    updated.update(
        {
            "status": POWER_STATUS_COMPLETED,
            "updated_at": int(deps.clock()),
        }
    )
    try:
        deps.state_store.save(updated)
    except Exception as exc:  # noqa: BLE001 - retry idempotently; switch_1=false is safe to repeat
        logger.error(
            "power_switch_off_failed stage=state_save request_id=%s exception_type=%s status_code=%s",
            request_id,
            type(exc).__name__,
            _status_code(exc),
        )
        raise
    logger.info("power_switch_off_completed request_id=%s status=completed", request_id)


def _status_code(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        metadata = response.get("ResponseMetadata")
        if isinstance(metadata, dict):
            http_status = metadata.get("HTTPStatusCode")
            if isinstance(http_status, int) and not isinstance(http_status, bool):
                return http_status
    return None
