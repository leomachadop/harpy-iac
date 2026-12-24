#!/usr/bin/env python3
"""Register the HarpyBot command menu in Telegram (Bot API setMyCommands).

The "/" command menu in Telegram clients only shows commands registered with
setMyCommands (or BotFather /setcommands). This script keeps that registration
versioned in the repository:

- scope "default": the commands every user sees (config key "default");
- scope "chat" for each admin private chat: the full admin list (config key "admin");
- scope "chat_member" (chat_id = group, user_id = admin) for each admin in each known
  group/supergroup, so the admin also sees the full list inside groups and forum topics,
  where the private-chat scope does not apply.

Sources (the same ones the webhook Lambda uses):
- Admin chat ids: the SSM allowlist (/<project>/allowed-users, JSON
  {"<from.id>": "<profile>"}), every key whose profile is "admin". In a private
  chat the chat id equals from.id. Override the parameter name with
  ALLOWED_USERS_PARAM.
- Group chat ids: the SSM supergroup routing map (/<project>/group-profiles, JSON
  {"<chat_id>": "<profile>"}), every key; plus PARTNER_CHAT_ID when it is a group id
  (negative); plus the optional "group_chat_ids" list in the config file and the
  optional comma-separated TELEGRAM_COMMAND_GROUP_CHAT_IDS environment variable.
  Override the parameter name with GROUP_PROFILES_PARAM. A missing parameter means
  no groups.
- Bot token: TELEGRAM_BOT_TOKEN from the environment when set (CI passes the
  GitHub secret that Terraform writes into the Lambda environment). Otherwise it
  is read from the TELEGRAM_BOT_TOKEN environment variable of the webhook Lambda
  (<project>-webhook) with lambda:GetFunctionConfiguration.

After writing, every scope is read back with getMyCommands and compared with the
expected list; any mismatch exits non-zero. The token is never printed.

Usage:
  python scripts/set_telegram_commands.py            # apply and verify
  python scripts/set_telegram_commands.py --dry-run  # show the planned calls only
  python scripts/set_telegram_commands.py --verify-only
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

DEFAULT_PROJECT_NAME = "harpy-bot"
DEFAULT_REGION = "sa-east-1"
DEFAULT_API_BASE = "https://api.telegram.org"
ADMIN_PROFILE = "admin"
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "telegram_commands.json"
HTTP_TIMEOUT_SECONDS = 20

_COMMAND_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_USER_ID_RE = re.compile(r"^[0-9]+$")
_CHAT_ID_RE = re.compile(r"^-?[0-9]+$")


class CommandMenuError(Exception):
    """Configuration, AWS or Telegram error; the message never contains the token."""


# --------------------------------------------------------------------------- config


def load_command_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load and validate the command lists from the JSON config file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CommandMenuError(f"cannot read command config {path}: {type(exc).__name__}") from None
    if not isinstance(data, dict):
        raise CommandMenuError("command config must be a JSON object")
    config: dict[str, list[dict[str, str]]] = {}
    for key in ("default", "admin"):
        commands = data.get(key)
        if not isinstance(commands, list) or not commands:
            raise CommandMenuError(f"command config key '{key}' must be a non-empty list")
        cleaned: list[dict[str, str]] = []
        for item in commands:
            if not isinstance(item, dict):
                raise CommandMenuError(f"command config '{key}' entries must be objects")
            command = item.get("command")
            description = item.get("description")
            if not isinstance(command, str) or not _COMMAND_RE.fullmatch(command):
                raise CommandMenuError(
                    f"command config '{key}': command must be 1-32 chars of a-z, 0-9 or _"
                )
            if not isinstance(description, str) or not 1 <= len(description) <= 256:
                raise CommandMenuError(
                    f"command config '{key}': description must be 1-256 characters"
                )
            cleaned.append({"command": command, "description": description})
        config[key] = cleaned
    if "group_chat_ids" in data:
        config["group_chat_ids"] = data["group_chat_ids"]
    return config


def admin_chat_ids_from_allowlist(raw: str) -> list[int]:
    """Return the sorted user ids whose allowlist profile is "admin"."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise CommandMenuError("allowed users parameter is not valid JSON") from None
    if not isinstance(data, dict):
        raise CommandMenuError("allowed users parameter must be a JSON object")
    ids: set[int] = set()
    for user_id, profile in data.items():
        key = str(user_id).strip()
        if isinstance(profile, str) and profile.strip() == ADMIN_PROFILE:
            if not _USER_ID_RE.fullmatch(key):
                raise CommandMenuError("admin allowlist key is not a numeric user id")
            ids.add(int(key))
    if not ids:
        raise CommandMenuError('no user with profile "admin" in the allowed users parameter')
    return sorted(ids)


def _parse_group_id(value: Any, source: str) -> int:
    key = str(value).strip()
    if isinstance(value, bool) or not _CHAT_ID_RE.fullmatch(key):
        raise CommandMenuError(f"{source}: group chat id is not an integer")
    chat_id = int(key)
    if chat_id >= 0:
        raise CommandMenuError(f"{source}: group chat ids must be negative")
    return chat_id


def group_chat_ids_from_group_profiles(raw: str | None) -> list[int]:
    """Return the group/supergroup chat ids mapped in the SSM group-profiles parameter."""
    if raw is None or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        raise CommandMenuError("group profiles parameter is not valid JSON") from None
    if not isinstance(data, dict):
        raise CommandMenuError("group profiles parameter must be a JSON object")
    return sorted({_parse_group_id(chat_id, "group profiles parameter") for chat_id in data})


def optional_group_chat_ids(config_values: Any, env_value: str | None) -> list[int]:
    """Return extra group ids from the config "group_chat_ids" list and the env list."""
    ids: set[int] = set()
    if config_values is not None:
        if not isinstance(config_values, list):
            raise CommandMenuError("command config 'group_chat_ids' must be a list")
        for value in config_values:
            ids.add(_parse_group_id(value, "command config 'group_chat_ids'"))
    for part in (env_value or "").split(","):
        if part.strip():
            ids.add(_parse_group_id(part, "TELEGRAM_COMMAND_GROUP_CHAT_IDS"))
    return sorted(ids)


def partner_group_chat_id(value: str | None) -> list[int]:
    """PARTNER_CHAT_ID only counts as a group when it is negative (private chats are positive)."""
    text = (value or "").strip()
    if not text or not _CHAT_ID_RE.fullmatch(text):
        return []
    chat_id = int(text)
    return [chat_id] if chat_id < 0 else []


def build_scopes(
    config: dict[str, list[dict[str, str]]],
    admin_chat_ids: list[int],
    group_chat_ids: list[int] | None = None,
) -> list[tuple[str, dict[str, Any], list[dict[str, str]]]]:
    """Return (label, scope, commands) for default, each admin chat and each admin in each group."""
    scopes: list[tuple[str, dict[str, Any], list[dict[str, str]]]] = [
        ("default", {"type": "default"}, config["default"])
    ]
    for chat_id in admin_chat_ids:
        scopes.append((f"admin chat {chat_id}", {"type": "chat", "chat_id": chat_id}, config["admin"]))
    for group_id in sorted(set(group_chat_ids or [])):
        for admin_id in admin_chat_ids:
            scopes.append(
                (
                    f"admin {admin_id} in group {group_id}",
                    {"type": "chat_member", "chat_id": group_id, "user_id": admin_id},
                    config["admin"],
                )
            )
    return scopes


def commands_match(actual: Any, expected: list[dict[str, str]]) -> bool:
    """Compare command lists by command and description, in order."""
    if not isinstance(actual, list) or len(actual) != len(expected):
        return False
    for got, want in zip(actual, expected):
        if not isinstance(got, dict):
            return False
        if got.get("command") != want["command"] or got.get("description") != want["description"]:
            return False
    return True


def format_commands(commands: Any) -> str:
    if not isinstance(commands, list):
        return repr(commands)
    return ", ".join(
        f"/{c.get('command')} - {c.get('description')}" if isinstance(c, dict) else repr(c)
        for c in commands
    ) or "(empty)"


# --------------------------------------------------------------------------- sources


def project_name() -> str:
    return os.environ.get("PROJECT_NAME", "").strip() or DEFAULT_PROJECT_NAME


def allowed_users_parameter_name() -> str:
    return os.environ.get("ALLOWED_USERS_PARAM", "").strip() or f"/{project_name()}/allowed-users"


def group_profiles_parameter_name() -> str:
    return os.environ.get("GROUP_PROFILES_PARAM", "").strip() or f"/{project_name()}/group-profiles"


def webhook_function_name() -> str:
    return os.environ.get("WEBHOOK_FUNCTION_NAME", "").strip() or f"{project_name()}-webhook"


def aws_region() -> str:
    return os.environ.get("AWS_REGION", "").strip() or DEFAULT_REGION


def read_allowed_users(ssm_client: Any, parameter_name: str) -> str:
    try:
        return ssm_client.get_parameter(Name=parameter_name)["Parameter"]["Value"]
    except Exception as exc:  # botocore errors carry no secrets, but keep the message short
        raise CommandMenuError(
            f"cannot read SSM parameter {parameter_name}: {type(exc).__name__}"
        ) from None


def read_group_profiles(ssm_client: Any, parameter_name: str) -> str | None:
    """Return the raw group-profiles value, or None when the parameter does not exist."""
    try:
        return ssm_client.get_parameter(Name=parameter_name)["Parameter"]["Value"]
    except Exception as exc:
        if type(exc).__name__ == "ParameterNotFound":
            return None
        raise CommandMenuError(
            f"cannot read SSM parameter {parameter_name}: {type(exc).__name__}"
        ) from None


def resolve_partner_chat_id(lambda_client_factory: Callable[[], Any]) -> str:
    """PARTNER_CHAT_ID from the environment, else from the webhook Lambda environment."""
    if "PARTNER_CHAT_ID" in os.environ:
        return os.environ["PARTNER_CHAT_ID"].strip()
    try:
        response = lambda_client_factory().get_function_configuration(FunctionName=webhook_function_name())
        return str(response.get("Environment", {}).get("Variables", {}).get("PARTNER_CHAT_ID", "")).strip()
    except Exception:
        # Optional source: without permission to read the Lambda, rely on the other group sources.
        return ""


def resolve_bot_token(lambda_client_factory: Callable[[], Any]) -> tuple[str, str]:
    """Return (token, source). Environment first, then the webhook Lambda env."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if token:
        return token, "environment variable TELEGRAM_BOT_TOKEN"
    function_name = webhook_function_name()
    try:
        response = lambda_client_factory().get_function_configuration(FunctionName=function_name)
        token = str(response.get("Environment", {}).get("Variables", {}).get("TELEGRAM_BOT_TOKEN", "")).strip()
    except Exception as exc:
        raise CommandMenuError(
            f"TELEGRAM_BOT_TOKEN is not set and cannot be read from Lambda {function_name}: "
            f"{type(exc).__name__}"
        ) from None
    if not token:
        raise CommandMenuError(
            f"TELEGRAM_BOT_TOKEN is not set and Lambda {function_name} has no TELEGRAM_BOT_TOKEN"
        )
    return token, f"Lambda {function_name} environment"


# --------------------------------------------------------------------------- telegram


class TelegramClient:
    """Minimal Bot API client that never exposes the token in errors."""

    def __init__(self, token: str, api_base: str = DEFAULT_API_BASE) -> None:
        self._token = token
        self._api_base = api_base.rstrip("/")

    def call(self, method: str, payload: dict[str, Any]) -> Any:
        request = urllib.request.Request(
            f"{self._api_base}/bot{self._token}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            description = _telegram_description(body) or f"HTTP {exc.code}"
            raise CommandMenuError(f"{method} failed: {self._redact(description)}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise CommandMenuError(f"{method} failed: {type(exc).__name__}") from None
        try:
            data = json.loads(body)
        except ValueError:
            raise CommandMenuError(f"{method} returned a non-JSON response") from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            description = data.get("description", "unknown error") if isinstance(data, dict) else "invalid response"
            raise CommandMenuError(f"{method} failed: {self._redact(str(description))}")
        return data.get("result")

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "[REDACTED]") if self._token else text


def _telegram_description(body: str) -> str | None:
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("description"), str):
        return data["description"]
    return None


# --------------------------------------------------------------------------- main


def sync_command_menu(
    telegram: Any,
    scopes: list[tuple[str, dict[str, Any], list[dict[str, str]]]],
    *,
    verify_only: bool = False,
    out: Callable[[str], None] = print,
) -> bool:
    """Apply (unless verify_only) and verify every scope. Return True when all match."""
    if not verify_only:
        for label, scope, commands in scopes:
            telegram.call("setMyCommands", {"commands": commands, "scope": scope})
            out(f"setMyCommands [{label}]: {format_commands(commands)}")
    ok = True
    for label, scope, commands in scopes:
        actual = telegram.call("getMyCommands", {"scope": scope})
        if commands_match(actual, commands):
            out(f"getMyCommands [{label}]: OK ({format_commands(actual)})")
        else:
            ok = False
            out(
                f"getMyCommands [{label}]: MISMATCH expected {format_commands(commands)}; "
                f"got {format_commands(actual)}"
            )
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register the HarpyBot Telegram command menu.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="print the planned calls without calling Telegram")
    mode.add_argument("--verify-only", action="store_true", help="only read and compare with getMyCommands")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="command list JSON file")
    args = parser.parse_args(argv)

    try:
        import boto3  # provided by the Lambda runtime and by requirements-dev.txt

        config = load_command_config(args.config)
        parameter_name = allowed_users_parameter_name()
        region = aws_region()
        raw = read_allowed_users(boto3.client("ssm", region_name=region), parameter_name)
        admin_ids = admin_chat_ids_from_allowlist(raw)
        print(f"Admin chat ids from SSM {parameter_name}: {', '.join(str(i) for i in admin_ids)}")

        group_param = group_profiles_parameter_name()
        ssm_groups = group_chat_ids_from_group_profiles(
            read_group_profiles(boto3.client("ssm", region_name=region), group_param)
        )
        lambda_factory = lambda: boto3.client("lambda", region_name=region)
        partner_groups = partner_group_chat_id(resolve_partner_chat_id(lambda_factory))
        extra_groups = optional_group_chat_ids(
            config.get("group_chat_ids"), os.environ.get("TELEGRAM_COMMAND_GROUP_CHAT_IDS")
        )
        group_ids = sorted(set(ssm_groups) | set(partner_groups) | set(extra_groups))
        print(
            f"Group chat ids (SSM {group_param}, PARTNER_CHAT_ID, optional lists): "
            + (", ".join(str(i) for i in group_ids) or "none")
        )
        scopes = build_scopes(config, admin_ids, group_ids)

        if args.dry_run:
            for label, scope, commands in scopes:
                print(f"would setMyCommands [{label}] scope={json.dumps(scope)}: {format_commands(commands)}")
            return 0

        token, source = resolve_bot_token(lambda_factory)
        print(f"Bot token source: {source}")
        api_base = os.environ.get("TELEGRAM_API_BASE", "").strip() or DEFAULT_API_BASE
        telegram = TelegramClient(token, api_base)
        me = telegram.call("getMe", {})
        if isinstance(me, dict):
            print(f"Bot: @{me.get('username')}")
        ok = sync_command_menu(telegram, scopes, verify_only=args.verify_only)
    except CommandMenuError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not ok:
        print("error: Telegram command menu does not match the expected configuration", file=sys.stderr)
        return 1
    print("Telegram command menu is up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
