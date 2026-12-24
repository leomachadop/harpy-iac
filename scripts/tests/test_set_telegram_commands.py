"""Tests for scripts/set_telegram_commands.py (no network, AWS or Telegram)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "set_telegram_commands.py"
CONFIG_PATH = REPO_ROOT / "config" / "telegram_commands.json"

_spec = importlib.util.spec_from_file_location("set_telegram_commands", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
stc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stc)


class FakeTelegram:
    def __init__(self, stored: dict[str, list[dict[str, str]]] | None = None, ignore_sets: bool = False) -> None:
        self.stored = stored or {}
        self.ignore_sets = ignore_sets
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, method: str, payload: dict[str, Any]) -> Any:
        self.calls.append((method, payload))
        key = json.dumps(payload["scope"], sort_keys=True)
        if method == "setMyCommands":
            if not self.ignore_sets:
                self.stored[key] = payload["commands"]
            return True
        if method == "getMyCommands":
            return self.stored.get(key, [])
        raise AssertionError(method)


def test_repo_config_matches_agreed_menu():
    config = stc.load_command_config(CONFIG_PATH)
    assert config["default"] == [{"command": "help", "description": "Show available commands"}]
    assert config["admin"] == [
        {"command": "help", "description": "Show available commands"},
        {"command": "stop", "description": "Interrupt running tasks"},
        {"command": "pcoff", "description": "Shut down the PC and cut its plug"},
        {"command": "pccancel", "description": "Cancel a pending PC shutdown"},
    ]


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"default": []},
        {"default": [{"command": "help", "description": "x"}]},
        {"default": [{"command": "/help", "description": "x"}], "admin": [{"command": "help", "description": "x"}]},
        {"default": [{"command": "help", "description": ""}], "admin": [{"command": "help", "description": "x"}]},
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, data: Any):
    path = tmp_path / "commands.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(stc.CommandMenuError):
        stc.load_command_config(path)


def test_admin_ids_single_and_multiple():
    raw = json.dumps({"300": "guest", "200": "admin", "100": "admin", "400": "partner"})
    assert stc.admin_chat_ids_from_allowlist(raw) == [100, 200]
    assert stc.admin_chat_ids_from_allowlist(json.dumps({"144894390": "admin"})) == [144894390]


@pytest.mark.parametrize(
    "raw",
    ["not json", "[]", json.dumps({"1": "guest"}), json.dumps({"-5": "admin"}), json.dumps({"abc": "admin"})],
)
def test_admin_ids_invalid_allowlist(raw: str):
    with pytest.raises(stc.CommandMenuError):
        stc.admin_chat_ids_from_allowlist(raw)


def test_build_scopes_default_then_each_admin():
    config = stc.load_command_config(CONFIG_PATH)
    scopes = stc.build_scopes(config, [11, 22])
    assert [scope for _, scope, _ in scopes] == [
        {"type": "default"},
        {"type": "chat", "chat_id": 11},
        {"type": "chat", "chat_id": 22},
    ]
    assert scopes[0][2] == config["default"]
    assert scopes[1][2] == config["admin"]
    assert scopes[2][2] == config["admin"]


def test_commands_match():
    expected = [{"command": "help", "description": "Show available commands"}]
    assert stc.commands_match([{"command": "help", "description": "Show available commands"}], expected)
    assert not stc.commands_match([], expected)
    assert not stc.commands_match([{"command": "help", "description": "Other"}], expected)
    assert not stc.commands_match(expected + expected, expected)
    assert not stc.commands_match(None, expected)


def test_sync_sets_then_verifies_every_scope():
    config = stc.load_command_config(CONFIG_PATH)
    scopes = stc.build_scopes(config, [11])
    telegram = FakeTelegram()
    lines: list[str] = []
    assert stc.sync_command_menu(telegram, scopes, out=lines.append)
    assert [m for m, _ in telegram.calls] == ["setMyCommands", "setMyCommands", "getMyCommands", "getMyCommands"]
    assert telegram.calls[0][1] == {"commands": config["default"], "scope": {"type": "default"}}
    assert telegram.calls[1][1] == {"commands": config["admin"], "scope": {"type": "chat", "chat_id": 11}}


def test_sync_detects_mismatch():
    config = stc.load_command_config(CONFIG_PATH)
    scopes = stc.build_scopes(config, [11])
    telegram = FakeTelegram(ignore_sets=True)
    assert not stc.sync_command_menu(telegram, scopes, out=lambda _: None)


def test_verify_only_does_not_write():
    config = stc.load_command_config(CONFIG_PATH)
    scopes = stc.build_scopes(config, [11])
    stored = {
        json.dumps({"type": "default"}, sort_keys=True): config["default"],
        json.dumps({"type": "chat", "chat_id": 11}, sort_keys=True): config["admin"],
    }
    telegram = FakeTelegram(stored=stored)
    assert stc.sync_command_menu(telegram, scopes, verify_only=True, out=lambda _: None)
    assert {m for m, _ in telegram.calls} == {"getMyCommands"}


def test_token_from_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")

    def fail() -> Any:
        raise AssertionError("Lambda must not be called when the env token is set")

    assert stc.resolve_bot_token(fail) == ("env-token", "environment variable TELEGRAM_BOT_TOKEN")


def test_token_falls_back_to_lambda_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("WEBHOOK_FUNCTION_NAME", raising=False)
    monkeypatch.delenv("PROJECT_NAME", raising=False)
    seen: list[str] = []

    class FakeLambda:
        def get_function_configuration(self, FunctionName: str) -> dict[str, Any]:
            seen.append(FunctionName)
            return {"Environment": {"Variables": {"TELEGRAM_BOT_TOKEN": "lambda-token"}}}

    token, source = stc.resolve_bot_token(FakeLambda)
    assert token == "lambda-token"
    assert seen == ["harpy-bot-webhook"]
    assert "harpy-bot-webhook" in source


def test_missing_token_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    class FakeLambda:
        def get_function_configuration(self, FunctionName: str) -> dict[str, Any]:
            return {}

    with pytest.raises(stc.CommandMenuError):
        stc.resolve_bot_token(FakeLambda)


def test_telegram_errors_never_include_token(monkeypatch: pytest.MonkeyPatch):
    import io
    import urllib.error

    token = "123456:SECRET-TOKEN"

    def fake_urlopen(request: Any, timeout: int) -> Any:
        raise urllib.error.HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(json.dumps({"ok": False, "description": f"Unauthorized {token}"}).encode()),
        )

    monkeypatch.setattr(stc.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(stc.CommandMenuError) as excinfo:
        stc.TelegramClient(token).call("getMe", {})
    assert token not in str(excinfo.value)
    assert "Unauthorized" in str(excinfo.value)


def test_group_ids_from_group_profiles():
    assert stc.group_chat_ids_from_group_profiles(json.dumps({"-100222": "casa", "-100111": "admin"})) == [-100222, -100111]
    assert stc.group_chat_ids_from_group_profiles("{}") == []
    assert stc.group_chat_ids_from_group_profiles(None) == []


@pytest.mark.parametrize("raw", ["not json", "[]", json.dumps({"123": "admin"}), json.dumps({"abc": "admin"})])
def test_group_ids_invalid_group_profiles(raw: str):
    with pytest.raises(stc.CommandMenuError):
        stc.group_chat_ids_from_group_profiles(raw)


def test_optional_group_ids_from_config_and_env():
    assert stc.optional_group_chat_ids([-100333, "-100444"], "-100444, -100555") == [-100555, -100444, -100333]
    assert stc.optional_group_chat_ids(None, None) == []
    assert stc.optional_group_chat_ids([], "") == []
    with pytest.raises(stc.CommandMenuError):
        stc.optional_group_chat_ids("nope", None)
    with pytest.raises(stc.CommandMenuError):
        stc.optional_group_chat_ids(None, "12345")


def test_partner_chat_id_counts_only_when_group():
    assert stc.partner_group_chat_id("-100777") == [-100777]
    assert stc.partner_group_chat_id("777") == []
    assert stc.partner_group_chat_id("") == []
    assert stc.partner_group_chat_id(None) == []


def test_build_scopes_adds_chat_member_for_each_admin_and_group():
    config = stc.load_command_config(CONFIG_PATH)
    scopes = stc.build_scopes(config, [11, 22], [-100999, -100888])
    assert [scope for _, scope, _ in scopes] == [
        {"type": "default"},
        {"type": "chat", "chat_id": 11},
        {"type": "chat", "chat_id": 22},
        {"type": "chat_member", "chat_id": -100999, "user_id": 11},
        {"type": "chat_member", "chat_id": -100999, "user_id": 22},
        {"type": "chat_member", "chat_id": -100888, "user_id": 11},
        {"type": "chat_member", "chat_id": -100888, "user_id": 22},
    ]
    assert all(commands == config["admin"] for _, scope, commands in scopes[1:])


def test_sync_sets_and_verifies_chat_member_scopes():
    config = stc.load_command_config(CONFIG_PATH)
    scopes = stc.build_scopes(config, [11], [-100999])
    telegram = FakeTelegram()
    assert stc.sync_command_menu(telegram, scopes, out=lambda _: None)
    member_scope = {"type": "chat_member", "chat_id": -100999, "user_id": 11}
    assert ("setMyCommands", {"commands": config["admin"], "scope": member_scope}) in telegram.calls
    assert ("getMyCommands", {"scope": member_scope}) in telegram.calls


def test_missing_group_profiles_parameter_means_no_groups():
    class ParameterNotFound(Exception):
        pass

    class FakeSsm:
        def get_parameter(self, Name: str) -> dict[str, Any]:
            raise ParameterNotFound(Name)

    assert stc.read_group_profiles(FakeSsm(), "/harpy-bot/group-profiles") is None


def test_partner_chat_id_from_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PARTNER_CHAT_ID", "-100123")

    def fail() -> Any:
        raise AssertionError("Lambda must not be called when PARTNER_CHAT_ID is in the environment")

    assert stc.resolve_partner_chat_id(fail) == "-100123"


def test_partner_chat_id_from_lambda_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("PARTNER_CHAT_ID", raising=False)

    class FakeLambda:
        def get_function_configuration(self, FunctionName: str) -> dict[str, Any]:
            return {"Environment": {"Variables": {"PARTNER_CHAT_ID": "456"}}}

    class BrokenLambda:
        def get_function_configuration(self, FunctionName: str) -> dict[str, Any]:
            raise RuntimeError("AccessDenied")

    assert stc.resolve_partner_chat_id(FakeLambda) == "456"
    assert stc.resolve_partner_chat_id(BrokenLambda) == ""
