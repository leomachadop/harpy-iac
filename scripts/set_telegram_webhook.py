#!/usr/bin/env python3
"""Synchronize the Telegram webhook with config/telegram_webhook.json.

The URL comes from the Terraform lambda_function_url output, and the webhook
secret comes from the SSM SecureString named by webhook_secret_parameter_name.
The bot token is resolved exactly as in scripts/set_telegram_commands.py.

Every apply calls setWebhook, including when the URL and update types already
match, because Telegram does not reveal secret_token. Pending updates are kept.
No credentials are printed or written to Terraform state by this script.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "config" / "telegram_webhook.json"
HTTP_TIMEOUT_SECONDS = 20
DEFAULT_API_BASE = "https://api.telegram.org"
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

_spec = importlib.util.spec_from_file_location(
    "harpy_telegram_commands", Path(__file__).resolve().parent / "set_telegram_commands.py"
)
assert _spec is not None and _spec.loader is not None
commands = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(commands)


class WebhookError(Exception):
    """Configuration, AWS or Telegram error without credentials in its message."""


def load_config(path: Path = CONFIG_PATH) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WebhookError(f"cannot read webhook config: {type(exc).__name__}") from None
    if not isinstance(data, dict) or set(data) != {"allowed_updates"}:
        raise WebhookError("webhook config must contain only 'allowed_updates'")
    updates = data["allowed_updates"]
    if (
        not isinstance(updates, list)
        or not updates
        or any(not isinstance(u, str) or not re.fullmatch(r"[a-z_]+", u) for u in updates)
        or len(set(updates)) != len(updates)
    ):
        raise WebhookError("allowed_updates must be a non-empty list of unique update types")
    return list(updates)


def terraform_output(name: str) -> str:
    try:
        result = subprocess.run(
            ["terraform", f"-chdir={REPO_ROOT / 'infra'}", "output", "-raw", name],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WebhookError(
            f"cannot read Terraform output {name}: {type(exc).__name__}"
        ) from None
    value = result.stdout.strip()
    if not value:
        raise WebhookError(f"Terraform output {name} is empty")
    return value


def resolve_infrastructure() -> dict[str, str]:
    url = terraform_output("lambda_function_url")
    try:
        parsed = urllib.parse.urlsplit(url)
        valid = (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
            and not any(c.isspace() for c in url)
        )
        parsed.port
    except ValueError:
        valid = False
    if not valid:
        raise WebhookError("Terraform lambda_function_url must be a valid HTTPS URL")
    return {
        "url": url,
        "function_name": terraform_output("lambda_function_name"),
        "secret_parameter": terraform_output("webhook_secret_parameter_name"),
        "region": terraform_output("aws_region"),
    }


def resolve_bot_token(lambda_factory: Any, function_name: str) -> tuple[str, str]:
    # Reuse the command-menu token resolution, targeting the Lambda from Terraform.
    class ScopedLambda:
        def get_function_configuration(self, **kwargs: Any) -> Any:
            return lambda_factory().get_function_configuration(FunctionName=function_name)

    try:
        return commands.resolve_bot_token(ScopedLambda)
    except commands.CommandMenuError:
        raise WebhookError(
            "TELEGRAM_BOT_TOKEN is not set and cannot be read from the webhook Lambda"
        ) from None


def read_webhook_secret(ssm_client: Any, parameter: str) -> str:
    try:
        data = ssm_client.get_parameter(Name=parameter, WithDecryption=True)["Parameter"]
        value = data["Value"]
        kind = data.get("Type")
    except Exception as exc:
        raise WebhookError(
            f"cannot read SSM parameter {parameter}: {type(exc).__name__}"
        ) from None
    if kind != "SecureString":
        raise WebhookError(f"SSM parameter {parameter} is not a SecureString")
    if not isinstance(value, str) or not _SECRET_RE.fullmatch(value):
        raise WebhookError(f"SSM parameter {parameter} has an empty or invalid webhook secret")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


class TelegramClient:
    """Minimal Bot API client that redacts the bot token and webhook secret."""

    def __init__(self, token: str, secret: str = "") -> None:
        self._token = token
        self._secret = secret

    def _redact(self, text: str) -> str:
        for secret in (self._token, self._secret):
            if secret:
                text = text.replace(secret, "[REDACTED]")
        return text

    def call(self, method: str, payload: dict[str, Any]) -> Any:
        try:
            request = urllib.request.Request(
                f"{DEFAULT_API_BASE}/bot{self._token}/{method}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.build_opener(_NoRedirect()).open(
                request, timeout=HTTP_TIMEOUT_SECONDS
            ) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            description = f"HTTP {exc.code}"
            try:
                detail = commands._telegram_description(
                    exc.read().decode("utf-8", errors="replace")
                )
                if detail:
                    description = detail
            except OSError:
                pass
            raise WebhookError(self._redact(f"{method} failed: {description}")) from None
        except Exception as exc:
            raise WebhookError(f"{method} failed: {type(exc).__name__}") from None
        try:
            data = json.loads(body)
        except ValueError:
            raise WebhookError(f"{method} returned a non-JSON response") from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            description = (
                data.get("description", "unknown error")
                if isinstance(data, dict)
                else "invalid response"
            )
            raise WebhookError(self._redact(f"{method} failed: {description}"))
        return data.get("result")


def _webhook_info(telegram: Any) -> dict[str, Any]:
    info = telegram.call("getWebhookInfo", {})
    if not isinstance(info, dict):
        raise WebhookError("getWebhookInfo returned an invalid response")
    return info


def sync_webhook(
    telegram: Any,
    url: str,
    updates: list[str],
    secret: str = "",
    *,
    verify_only: bool = False,
) -> None:
    connections = None
    if not verify_only:
        if not secret:
            raise WebhookError("webhook secret is required")
        current = _webhook_info(telegram)
        if current.get("has_custom_certificate"):
            raise WebhookError(
                "existing webhook uses a custom certificate; refusing to replace it"
            )
        payload: dict[str, Any] = {
            "url": url,
            "secret_token": secret,
            "allowed_updates": updates,
        }
        connections = current.get("max_connections")
        if connections is not None:
            if (
                isinstance(connections, bool)
                or not isinstance(connections, int)
                or not 1 <= connections <= 100
            ):
                raise WebhookError("getWebhookInfo returned an invalid max_connections value")
            payload["max_connections"] = connections
        if telegram.call("setWebhook", payload) is not True:
            raise WebhookError("setWebhook did not confirm the update")
        print("setWebhook: OK")

    info = _webhook_info(telegram)
    actual = info.get("allowed_updates")
    mismatches = []
    if info.get("url") != url:
        mismatches.append("url")
    if not (
        isinstance(actual, list)
        and all(isinstance(item, str) for item in actual)
        and sorted(actual) == sorted(updates)
    ):
        mismatches.append("allowed_updates")
    if connections is not None and info.get("max_connections") != connections:
        mismatches.append("max_connections")
    if mismatches:
        raise WebhookError("getWebhookInfo mismatch: " + ", ".join(mismatches))
    print("getWebhookInfo: OK (allowed_updates=" + json.dumps(updates) + ")")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="show the planned subscription without contacting AWS or Telegram",
    )
    mode.add_argument(
        "--verify-only",
        action="store_true",
        help="only verify the current subscription with getWebhookInfo",
    )
    args = parser.parse_args(argv)
    try:
        if (
            os.environ.get("GITHUB_ACTIONS") == "true"
            and not args.dry_run
            and not args.verify_only
            and (
                os.environ.get("GITHUB_REF") != "refs/heads/main"
                or os.environ.get("GITHUB_EVENT_NAME") not in ("push", "workflow_dispatch")
            )
        ):
            raise WebhookError("webhook updates in GitHub Actions are allowed only on main deploys")
        updates = load_config()
        infra = resolve_infrastructure()
        if args.dry_run:
            print(
                "would setWebhook: "
                + json.dumps(
                    {
                        "url": infra["url"],
                        "allowed_updates": updates,
                        "secret_token": f"<SSM {infra['secret_parameter']}>",
                    }
                )
            )
            return 0

        import boto3

        clients: dict[str, Any] = {}

        def client(name: str) -> Any:
            if name not in clients:
                clients[name] = boto3.client(name, region_name=infra["region"])
            return clients[name]

        token, source = resolve_bot_token(lambda: client("lambda"), infra["function_name"])
        print(f"Bot token source: {source}")
        secret = ""
        if not args.verify_only:
            secret = read_webhook_secret(client("ssm"), infra["secret_parameter"])
        sync_webhook(
            TelegramClient(token, secret),
            infra["url"],
            updates,
            secret,
            verify_only=args.verify_only,
        )
    except WebhookError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(
            f"error: webhook synchronization failed: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    print("Telegram webhook is up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
