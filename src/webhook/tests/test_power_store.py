"""Power state store helpers (SSM /harpy-bot/power-state)."""

from __future__ import annotations

import json
import uuid

import pytest

import power_store
from helpers import POWER_STATE_PARAM, FakeAwsClientError, FakeSsmClient


def test_load_missing_parameter_returns_empty_state():
    ssm = FakeSsmClient({})
    store = power_store.PowerStateStore(ssm, POWER_STATE_PARAM)

    state = store.load()

    assert state == {
        "active_request_id": None,
        "status": None,
        "requested_at": None,
        "cancelled_at": None,
        "updated_at": None,
        "superseded_request_ids": [],
    }


def test_load_blank_value_returns_empty_state():
    ssm = FakeSsmClient({POWER_STATE_PARAM: "   "})
    store = power_store.PowerStateStore(ssm, POWER_STATE_PARAM)

    assert store.load()["active_request_id"] is None


def test_load_invalid_json_raises_power_state_error():
    ssm = FakeSsmClient({POWER_STATE_PARAM: "{not-json"})
    store = power_store.PowerStateStore(ssm, POWER_STATE_PARAM)

    with pytest.raises(power_store.PowerStateError) as excinfo:
        store.load()

    assert excinfo.value.reason == "invalid_state_json"


def test_load_non_object_raises_power_state_error():
    ssm = FakeSsmClient({POWER_STATE_PARAM: "[]"})
    store = power_store.PowerStateStore(ssm, POWER_STATE_PARAM)

    with pytest.raises(power_store.PowerStateError) as excinfo:
        store.load()

    assert excinfo.value.reason == "state_not_object"


def test_load_propagates_other_ssm_errors():
    ssm = FakeSsmClient(
        {POWER_STATE_PARAM: "{}"},
        failures={POWER_STATE_PARAM: FakeAwsClientError("AccessDenied", 403)},
    )
    store = power_store.PowerStateStore(ssm, POWER_STATE_PARAM)

    with pytest.raises(FakeAwsClientError):
        store.load()


def test_save_serializes_five_fields_without_empty_history():
    ssm = FakeSsmClient({POWER_STATE_PARAM: "{}"})
    store = power_store.PowerStateStore(ssm, POWER_STATE_PARAM)
    request_id = str(uuid.uuid4())

    store.save(
        {
            "active_request_id": request_id,
            "status": "requested",
            "requested_at": 1700000000,
            "cancelled_at": None,
            "updated_at": 1700000001,
            "superseded_request_ids": [],
        }
    )

    saved = json.loads(ssm.parameters[POWER_STATE_PARAM])
    assert saved == {
        "active_request_id": request_id,
        "status": "requested",
        "requested_at": 1700000000,
        "cancelled_at": None,
        "updated_at": 1700000001,
    }
    assert ssm.put_calls[0]["Type"] == "String"
    assert ssm.put_calls[0]["Overwrite"] is True


def test_save_persists_deduplicated_bounded_superseded_history():
    ssm = FakeSsmClient({POWER_STATE_PARAM: "{}"})
    store = power_store.PowerStateStore(ssm, POWER_STATE_PARAM)
    history = [str(uuid.UUID(int=index)) for index in range(1, 30)] + ["00000000-0000-0000-0000-000000000001"]

    store.save(
        {
            "active_request_id": str(uuid.UUID(int=99)),
            "status": "requested",
            "requested_at": 1,
            "cancelled_at": None,
            "updated_at": 2,
            "superseded_request_ids": history,
        }
    )

    saved = json.loads(ssm.parameters[POWER_STATE_PARAM])
    superseded = saved["superseded_request_ids"]
    assert len(superseded) == power_store.MAX_SUPERSEDED_REQUEST_IDS
    assert len(set(superseded)) == len(superseded)
    assert superseded[-1] == str(uuid.UUID(int=29))
    roundtrip = store.load()
    assert roundtrip["superseded_request_ids"] == superseded


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("33333333-3333-4333-8333-333333333333", "33333333-3333-4333-8333-333333333333"),
        (" 33333333-3333-4333-8333-333333333333 ", "33333333-3333-4333-8333-333333333333"),
        ("33333333-3333-4333-8333-333333333333".upper(), "33333333-3333-4333-8333-333333333333"),
        ("not-a-uuid", None),
        ("", None),
        (None, None),
        (123, None),
        (True, None),
    ],
)
def test_canonical_uuid(value, expected):
    assert power_store.canonical_uuid(value) == expected
