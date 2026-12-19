import json

import pytest

import users_store
from helpers import (
    ALLOWED_USERS_PARAM,
    GROUP_PROFILES_PARAM,
    WEBHOOK_SECRET_PARAM,
    FakeClock,
    FakeSsmClient,
)


def make_store(
    users,
    *,
    group_profiles=None,
    clock=None,
    ssm=None,
    ttl_seconds=users_store.ALLOWED_USERS_CACHE_TTL_SECONDS,
    partner_chat_id=None,
    with_group_profiles=True,
):
    clock = clock or FakeClock()
    if ssm is None:
        raw = users if isinstance(users, str) else json.dumps(users)
        parameters = {ALLOWED_USERS_PARAM: raw}
        if with_group_profiles:
            if isinstance(group_profiles, str):
                parameters[GROUP_PROFILES_PARAM] = group_profiles
            else:
                parameters[GROUP_PROFILES_PARAM] = json.dumps(group_profiles or {})
        ssm = FakeSsmClient(parameters)
    store = users_store.UsersStore(
        ssm,
        ALLOWED_USERS_PARAM,
        partner_chat_id=partner_chat_id,
        group_profiles_parameter_name=(
            GROUP_PROFILES_PARAM if with_group_profiles else None
        ),
        ttl_seconds=ttl_seconds,
        clock=clock,
    )
    return store, ssm, clock


def test_private_chat_returns_profile_from_json():
    store, _, _ = make_store({"111": "admin", "222": "guest"})

    assert store.resolve_profile(111, "private") == "admin"
    assert store.resolve_profile(222, "private") == "guest"


def test_private_chat_returns_partner_when_mapped_in_json():
    store, _, _ = make_store({"555": "partner"})

    assert store.resolve_profile(555, "private", 555) == "partner"


def test_configured_partner_private_chat_returns_partner_profile():
    store, _, _ = make_store({"111": "admin"}, partner_chat_id=555)

    assert store.resolve_profile(555, "private", 555) == "partner"
    assert store.resolve_profile(111, "private", 999) == "admin"
    assert store.resolve_profile(555, "private", 999) is None


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
def test_partner_chat_id_in_group_still_returns_casa(chat_type):
    store, _, _ = make_store({"555": "partner"}, partner_chat_id=-100555)

    assert store.resolve_profile(555, chat_type, -100555) == "casa"


def test_partner_chat_id_is_ignored_for_non_private_chat_types():
    store, _, _ = make_store({"111": "admin"}, partner_chat_id=555)

    assert store.resolve_profile(111, "channel", 555) == "admin"


@pytest.mark.parametrize("partner_chat_id", ["555", True])
def test_invalid_partner_chat_id_type_raises_value_error(partner_chat_id):
    with pytest.raises(ValueError):
        users_store.UsersStore(
            FakeSsmClient({ALLOWED_USERS_PARAM: "{}"}),
            ALLOWED_USERS_PARAM,
            partner_chat_id=partner_chat_id,
        )


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
def test_group_and_supergroup_return_casa(chat_type):
    store, _, _ = make_store({"111": "guest"})

    assert store.resolve_profile(111, chat_type) == "casa"


def test_unknown_user_returns_none():
    store, _, _ = make_store({"111": "admin"})

    assert store.resolve_profile(999, "private") is None
    assert store.resolve_profile(999, "group") is None


def test_large_numeric_id_matches_string_key():
    store, _, _ = make_store({"1234567890123": "admin"})

    assert store.resolve_profile(1234567890123, "private") == "admin"


def test_empty_object_allows_nobody():
    store, _, _ = make_store("{}")

    assert store.resolve_profile(111, "private") is None


def test_reads_ssm_without_decryption_and_caches_for_60_seconds():
    clock = FakeClock()
    ssm = FakeSsmClient({ALLOWED_USERS_PARAM: json.dumps({"111": "admin"})})
    store = users_store.UsersStore(ssm, ALLOWED_USERS_PARAM, clock=clock)

    assert store.resolve_profile(111, "private") == "admin"
    assert ssm.calls == [{"Name": ALLOWED_USERS_PARAM, "WithDecryption": False}]

    clock.advance(59)
    assert store.resolve_profile(111, "private") == "admin"
    assert len(ssm.calls) == 1

    # After 60s the cache expires and the parameter is re-read (dynamic allowlist).
    ssm.parameters[ALLOWED_USERS_PARAM] = json.dumps({"333": "guest"})
    clock.advance(1)
    assert store.resolve_profile(111, "private") is None
    assert store.resolve_profile(333, "private") == "guest"
    assert len(ssm.calls) == 2


def test_custom_ttl_is_respected():
    clock = FakeClock()
    store, ssm, _ = make_store({"111": "admin"}, clock=clock, ttl_seconds=5)

    store.resolve_profile(111, "private")
    clock.advance(4)
    store.resolve_profile(111, "private")
    assert len(ssm.calls) == 1

    clock.advance(1)
    store.resolve_profile(111, "private")
    assert len(ssm.calls) == 2


def test_ssm_failure_is_not_cached():
    clock = FakeClock()
    ssm = FakeSsmClient(
        {ALLOWED_USERS_PARAM: json.dumps({"111": "admin"})},
        failures={ALLOWED_USERS_PARAM: RuntimeError("ssm unavailable")},
    )
    store = users_store.UsersStore(ssm, ALLOWED_USERS_PARAM, clock=clock)

    with pytest.raises(RuntimeError):
        store.resolve_profile(111, "private")

    del ssm.failures[ALLOWED_USERS_PARAM]
    assert store.resolve_profile(111, "private") == "admin"
    assert len(ssm.calls) == 2


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        "{",
    ],
)
def test_invalid_json_raises_json_decode_error(raw):
    store, _, _ = make_store(raw)

    with pytest.raises(json.JSONDecodeError):
        store.resolve_profile(111, "private")


@pytest.mark.parametrize(
    "raw",
    [
        '["111", "222"]',
        '"admin"',
        "123",
        "null",
    ],
)
def test_non_object_json_raises_value_error(raw):
    store, _, _ = make_store(raw)

    with pytest.raises(ValueError):
        store.resolve_profile(111, "private")


@pytest.mark.parametrize(
    "raw",
    [
        '{"111": 5}',
        '{"111": ""}',
        '{"111": "   "}',
        '{"111": null}',
        '{"111": {"role": "admin"}}',
    ],
)
def test_invalid_profile_values_raise_value_error(raw):
    store, _, _ = make_store(raw)

    with pytest.raises(ValueError):
        store.resolve_profile(111, "private")


def test_cached_parameter_decrypts_secure_string_and_caches_for_60_seconds():
    clock = FakeClock()
    ssm = FakeSsmClient({WEBHOOK_SECRET_PARAM: "s3cr3t-value"})
    parameter = users_store.CachedParameter(
        ssm, WEBHOOK_SECRET_PARAM, ttl_seconds=60, with_decryption=True, clock=clock
    )

    assert parameter.get() == "s3cr3t-value"
    assert parameter.get() == "s3cr3t-value"
    assert ssm.calls == [{"Name": WEBHOOK_SECRET_PARAM, "WithDecryption": True}]

    clock.advance(60)
    assert parameter.get() == "s3cr3t-value"
    assert len(ssm.calls) == 2


def test_cached_parameter_invalidate_forces_refetch():
    clock = FakeClock()
    ssm = FakeSsmClient({WEBHOOK_SECRET_PARAM: "old"})
    parameter = users_store.CachedParameter(
        ssm, WEBHOOK_SECRET_PARAM, with_decryption=True, clock=clock
    )

    assert parameter.get() == "old"
    ssm.parameters[WEBHOOK_SECRET_PARAM] = "new"
    assert parameter.get() == "old"

    parameter.invalidate()
    assert parameter.get() == "new"
    assert len(ssm.calls) == 2


# --- Supergroup chat mapping ---


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
def test_mapped_supergroup_routes_matching_sender_to_mapped_profile(chat_type):
    store, _, _ = make_store(
        {"111": "admin", "222": "guest"},
        group_profiles={"-100999": "admin"},
    )

    assert store.resolve_profile(111, chat_type, -100999) == "admin"


def test_mapped_supergroup_ignores_allowlisted_sender_with_other_profile():
    store, _, _ = make_store(
        {"111": "admin", "222": "guest"},
        group_profiles={"-100999": "admin"},
    )

    assert store.resolve_profile(222, "supergroup", -100999) is None
    # The same guest still reaches the default household profile elsewhere.
    assert store.resolve_profile(222, "supergroup", -100111) == "casa"


def test_unknown_sender_in_mapped_supergroup_is_ignored():
    store, _, _ = make_store({"111": "admin"}, group_profiles={"-100999": "admin"})

    assert store.resolve_profile(999, "supergroup", -100999) is None


def test_unmapped_supergroup_falls_back_to_casa():
    store, _, _ = make_store(
        {"111": "admin", "222": "guest"},
        group_profiles={"-100999": "admin"},
    )

    assert store.resolve_profile(111, "supergroup", -100111) == "casa"
    assert store.resolve_profile(222, "group", -100222) == "casa"


def test_supergroup_mapped_to_casa_serves_any_allowed_sender():
    store, _, _ = make_store(
        {"111": "admin", "222": "guest"},
        group_profiles={"-100999": "casa"},
    )

    assert store.resolve_profile(111, "supergroup", -100999) == "casa"
    assert store.resolve_profile(222, "supergroup", -100999) == "casa"


def test_mapped_supergroup_supports_partner_profile_for_matching_sender():
    store, _, _ = make_store(
        {"555": "partner", "111": "admin"},
        group_profiles={"-100555": "partner"},
    )

    assert store.resolve_profile(555, "supergroup", -100555) == "partner"
    assert store.resolve_profile(111, "supergroup", -100555) is None


def test_group_mapping_does_not_affect_private_chats():
    store, _, _ = make_store(
        {"111": "admin"},
        group_profiles={"111": "guest", "-100999": "admin"},
    )

    assert store.resolve_profile(111, "private", 111) == "admin"


def test_group_mapping_is_disabled_without_parameter_name():
    store, ssm, _ = make_store(
        {"111": "admin"}, with_group_profiles=False
    )

    assert store.resolve_profile(111, "supergroup", -100999) == "casa"
    assert all(call["Name"] != GROUP_PROFILES_PARAM for call in ssm.calls)


def test_private_chat_does_not_read_group_profiles_parameter():
    store, ssm, _ = make_store({"111": "admin"}, group_profiles={"-100999": "admin"})

    assert store.resolve_profile(111, "private", 111) == "admin"
    assert all(call["Name"] != GROUP_PROFILES_PARAM for call in ssm.calls)


def test_group_profiles_parameter_is_cached_and_refreshed_after_ttl():
    clock = FakeClock()
    ssm = FakeSsmClient(
        {
            ALLOWED_USERS_PARAM: json.dumps({"111": "admin"}),
            GROUP_PROFILES_PARAM: json.dumps({"-100999": "admin"}),
        }
    )
    store, _, _ = make_store(None, ssm=ssm, clock=clock)

    assert store.resolve_profile(111, "supergroup", -100999) == "admin"
    assert store.resolve_profile(111, "supergroup", -100999) == "admin"
    assert sum(1 for call in ssm.calls if call["Name"] == GROUP_PROFILES_PARAM) == 1

    ssm.parameters[GROUP_PROFILES_PARAM] = json.dumps({"-100999": "casa"})
    clock.advance(59)
    assert store.resolve_profile(111, "supergroup", -100999) == "admin"

    clock.advance(1)
    assert store.resolve_profile(111, "supergroup", -100999) == "casa"
    assert sum(1 for call in ssm.calls if call["Name"] == GROUP_PROFILES_PARAM) == 2


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        "{",
    ],
)
def test_invalid_group_profiles_json_raises_json_decode_error(raw):
    store, _, _ = make_store({"111": "admin"}, group_profiles=raw)

    with pytest.raises(json.JSONDecodeError):
        store.resolve_profile(111, "supergroup", -100999)


@pytest.mark.parametrize(
    "raw",
    [
        '["-100999"]',
        '"admin"',
        "123",
        "null",
        '{"not-a-chat-id": "admin"}',
        '{"-100999": "root"}',
        '{"-100999": ""}',
        '{"-100999": 5}',
        '{"-100999": {"role": "admin"}}',
    ],
)
def test_invalid_group_profiles_content_raises_value_error(raw):
    store, _, _ = make_store({"111": "admin"}, group_profiles=raw)

    with pytest.raises(ValueError):
        store.resolve_profile(111, "supergroup", -100999)


def test_group_profiles_ssm_failure_is_not_cached():
    clock = FakeClock()
    ssm = FakeSsmClient(
        {
            ALLOWED_USERS_PARAM: json.dumps({"111": "admin"}),
            GROUP_PROFILES_PARAM: json.dumps({"-100999": "admin"}),
        },
        failures={GROUP_PROFILES_PARAM: RuntimeError("ssm unavailable")},
    )
    store, _, _ = make_store(None, ssm=ssm, clock=clock)

    with pytest.raises(RuntimeError):
        store.resolve_profile(111, "supergroup", -100999)

    del ssm.failures[GROUP_PROFILES_PARAM]
    assert store.resolve_profile(111, "supergroup", -100999) == "admin"


@pytest.mark.parametrize("name", ["", "   ", 123])
def test_invalid_group_profiles_parameter_name_raises_value_error(name):
    with pytest.raises(ValueError):
        users_store.UsersStore(
            FakeSsmClient({ALLOWED_USERS_PARAM: "{}"}),
            ALLOWED_USERS_PARAM,
            group_profiles_parameter_name=name,
        )
