"""Power control state stored in SSM Parameter Store (``/harpy-bot/power-state``).

The state is a small JSON document shared by the webhook Lambda (Telegram
commands, ``/power/*`` routes) and the delayed power-cut consumer Lambda:

    {
      "active_request_id": "<uuid>" | null,
      "status": "requested" | "scheduled" | "cancelled" | "completed" | null,
      "requested_at": <epoch seconds> | null,
      "cancelled_at": <epoch seconds> | null,
      "updated_at": <epoch seconds> | null,
      "superseded_request_ids": ["<uuid>", ...]   # optional, bounded
    }

``superseded_request_ids`` is only persisted when non-empty; it records
previous pending requests that were replaced by a newer ``/pcoff confirm`` so
that a late ``/power/schedule-off`` for the old id is rejected explicitly.

No request id, token or payload is ever logged by this module.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable

POWER_STATUS_REQUESTED = "requested"
POWER_STATUS_SCHEDULED = "scheduled"
POWER_STATUS_CANCELLED = "cancelled"
POWER_STATUS_COMPLETED = "completed"
PENDING_POWER_STATUSES = frozenset({POWER_STATUS_REQUESTED, POWER_STATUS_SCHEDULED})
MAX_SUPERSEDED_REQUEST_IDS = 20


class PowerStateError(Exception):
    """Invalid power state payload (short reason code only, never the value)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def canonical_uuid(value: Any) -> str | None:
    """Return the canonical lowercase UUID string, or None when invalid."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except (ValueError, AttributeError, TypeError):
        return None


def empty_power_state() -> dict[str, Any]:
    return {
        "active_request_id": None,
        "status": None,
        "requested_at": None,
        "cancelled_at": None,
        "updated_at": None,
        "superseded_request_ids": [],
    }


def normalize_power_state(raw: Any) -> dict[str, Any]:
    """Return a well-formed in-memory state dict from raw JSON data."""
    if not isinstance(raw, dict):
        raise PowerStateError("state_not_object")
    raw_superseded = raw.get("superseded_request_ids")
    superseded: list[str] = []
    if isinstance(raw_superseded, list):
        for item in raw_superseded:
            if isinstance(item, str) and item and item not in superseded:
                superseded.append(item)
    state = empty_power_state()
    state.update(
        {
            "active_request_id": raw.get("active_request_id"),
            "status": raw.get("status"),
            "requested_at": raw.get("requested_at"),
            "cancelled_at": raw.get("cancelled_at"),
            "updated_at": raw.get("updated_at"),
            "superseded_request_ids": superseded[-MAX_SUPERSEDED_REQUEST_IDS:],
        }
    )
    return state


def serialize_power_state(state: dict[str, Any]) -> str:
    """Serialize the state, omitting the optional history when empty."""
    normalized = normalize_power_state(state)
    payload: dict[str, Any] = {
        "active_request_id": normalized["active_request_id"],
        "status": normalized["status"],
        "requested_at": normalized["requested_at"],
        "cancelled_at": normalized["cancelled_at"],
        "updated_at": normalized["updated_at"],
    }
    superseded = normalized["superseded_request_ids"]
    if superseded:
        payload["superseded_request_ids"] = superseded
    return json.dumps(payload, ensure_ascii=False)


class PowerStateStore:
    """Read and write the power state JSON parameter in SSM Parameter Store."""

    def __init__(
        self,
        ssm_client: Any,
        parameter_name: str,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._ssm_client = ssm_client
        self._parameter_name = parameter_name
        self._clock = clock

    def load(self) -> dict[str, Any]:
        try:
            response = self._ssm_client.get_parameter(
                Name=self._parameter_name,
                WithDecryption=False,
            )
        except Exception as exc:  # noqa: BLE001 - missing parameter means empty state
            if _is_parameter_not_found(exc):
                return empty_power_state()
            raise
        parameter = response.get("Parameter") if isinstance(response, dict) else None
        raw = parameter.get("Value") if isinstance(parameter, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            return empty_power_state()
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            raise PowerStateError("invalid_state_json") from None
        return normalize_power_state(data)

    def save(self, state: dict[str, Any]) -> None:
        self._ssm_client.put_parameter(
            Name=self._parameter_name,
            Value=serialize_power_state(state),
            Type="String",
            Overwrite=True,
        )

    def now(self) -> int:
        return int(self._clock())


def _is_parameter_not_found(exc: BaseException) -> bool:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error")
        if isinstance(error, dict) and error.get("Code") == "ParameterNotFound":
            return True
    return type(exc).__name__ == "ParameterNotFound"
