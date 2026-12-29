"""Tests for scripts/set_telegram_webhook.py (no network, AWS, Terraform or Telegram)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "set_telegram_webhook.py"

_spec = importlib.util.spec_from_file_location("set_telegram_webhook", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
stw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stw)

TOKEN = "fake-bot-token:123"
SECRET = "fake_webhook_secret"
URL = "https://example.lambda-url.sa-east-1.on.aws/"
UPDATES = ["message", "callback_query"]
CONDITION = (
    "github.ref == 'refs/heads/main' && (github.event_name == 'push' || "
    "(github.event_name == 'workflow_dispatch' && !inputs.plan_only))"
)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    for name in (
        "TELEGRAM_BOT_TOKEN", "PROJECT_NAME", "WEBHOOK_FUNCTION_NAME",
        "AWS_REGION", "GITHUB_ACTIONS", "GITHUB_REF", "GITHUB_EVENT_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    state = SimpleNamespace(
        outputs={
            "lambda_function_url": URL,
            "lambda_function_name": "custom-project-webhook",
            "webhook_secret_parameter_name": "/custom-project/telegram-webhook-secret",
            "aws_region": "sa-east-1",
        },
        info={"url": "https://old.example.com/", "allowed_updates": ["message"], "max_connections": 20},
        secret={"Type": "SecureString", "Value": SECRET},
        calls=[],
        ssm_calls=[],
        lambda_calls=[],
        clients=[],
        terraform_calls=[],
        failures={},
        set_result=True,
        ignore_set=False,
        responses=[],
    )

    def run(args: list[str], **kwargs: Any) -> Any:
        state.terraform_calls.append(args)
        assert args[:3] == ["terraform", f"-chdir={REPO_ROOT / 'infra'}", "output"]
        assert args[3] == "-raw"
        if "terraform" in state.failures:
            raise state.failures["terraform"]
        return SimpleNamespace(stdout=state.outputs[args[4]])

    class Lambda:
        def get_function_configuration(self, **kwargs: Any) -> Any:
            state.lambda_calls.append(kwargs)
            return {"Environment": {"Variables": {"TELEGRAM_BOT_TOKEN": TOKEN}}}

    class SSM:
        def get_parameter(self, **kwargs: Any) -> Any:
            state.ssm_calls.append(kwargs)
            if "ssm" in state.failures:
                raise state.failures["ssm"]
            return {"Parameter": state.secret}

    def client(name: str, **kwargs: Any) -> Any:
        state.clients.append((name, kwargs))
        return {"lambda": Lambda(), "ssm": SSM()}[name]

    class Response(io.BytesIO):
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: Any) -> None:
            self.close()

    class Opener:
        def open(self, request: Any, timeout: int) -> Any:
            method = request.full_url.rsplit("/", 1)[-1]
            assert request.full_url == f"https://api.telegram.org/bot{TOKEN}/{method}"
            assert request.get_method() == "POST"
            payload = json.loads(request.data)
            state.calls.append((method, payload))
            if method in state.failures:
                failure = state.failures[method]
                if isinstance(failure, Exception):
                    raise failure
                return Response(failure if isinstance(failure, bytes) else json.dumps(failure).encode())
            if method == "getWebhookInfo":
                result = dict(state.info)
            elif method == "setWebhook":
                result = state.set_result
                if result is True and not state.ignore_set:
                    state.info.update(
                        {k: payload[k] for k in ("url", "allowed_updates", "max_connections") if k in payload}
                    )
            else:
                raise AssertionError(method)
            return Response(json.dumps({"ok": True, "result": result}).encode())

    monkeypatch.setattr(stw.subprocess, "run", run)
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=client))
    monkeypatch.setattr(stw.urllib.request, "build_opener", lambda *args: Opener())
    return state


def methods(env: SimpleNamespace) -> list[str]:
    return [method for method, _ in env.calls]


def test_repo_config_subscribes_to_messages_and_callbacks():
    assert json.loads((REPO_ROOT / "config/telegram_webhook.json").read_text()) == {
        "allowed_updates": UPDATES
    }
    assert stw.load_config() == UPDATES


@pytest.mark.parametrize(
    "data",
    [
        [], {}, {"allowed_updates": []}, {"allowed_updates": "message"},
        {"allowed_updates": ["message", "message"]}, {"allowed_updates": [1]},
        {"allowed_updates": [""]}, {"allowed_updates": UPDATES, "drop_pending_updates": True},
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, data: Any):
    path = tmp_path / "webhook.json"
    path.write_text(json.dumps(data))
    with pytest.raises(stw.WebhookError):
        stw.load_config(path)


def test_applies_infrastructure_values_and_preserves_pending_updates(env, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    assert stw.main([]) == 0
    assert env.lambda_calls == []
    assert env.ssm_calls == [
        {"Name": "/custom-project/telegram-webhook-secret", "WithDecryption": True}
    ]
    assert env.clients == [("ssm", {"region_name": "sa-east-1"})]
    assert methods(env) == ["getWebhookInfo", "setWebhook", "getWebhookInfo"]
    assert env.calls[1][1] == {
        "url": URL,
        "secret_token": SECRET,
        "allowed_updates": UPDATES,
        "max_connections": 20,
    }
    assert not env.calls[1][1].get("drop_pending_updates", False)
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err
    assert SECRET not in output.out + output.err


def test_first_registration_uses_lambda_token(env):
    env.region = "eu-west-1"
    env.outputs["aws_region"] = env.region
    env.info = {"url": "", "pending_update_count": 3}
    assert stw.main([]) == 0
    assert env.lambda_calls == [{"FunctionName": "custom-project-webhook"}]
    assert all(kwargs == {"region_name": "eu-west-1"} for _, kwargs in env.clients)
    assert env.calls[1][1] == {"url": URL, "secret_token": SECRET, "allowed_updates": UPDATES}


def test_reapplies_matching_subscription_to_rotate_secret(env):
    env.info = {"url": URL, "allowed_updates": list(reversed(UPDATES))}
    env.secret["Value"] = "rotated_secret"
    assert stw.main([]) == 0
    assert env.calls[1][1]["secret_token"] == "rotated_secret"


def test_dry_run_does_not_read_secrets_or_contact_telegram(env, capsys):
    assert stw.main(["--dry-run"]) == 0
    assert env.calls == [] and env.ssm_calls == [] and env.clients == []
    output = capsys.readouterr().out
    assert URL in output and "callback_query" in output
    assert SECRET not in output


def test_verify_only_is_read_only(env):
    assert stw.main(["--verify-only"]) == 1
    env.info = {"url": URL, "allowed_updates": UPDATES}
    assert stw.main(["--verify-only"]) == 0
    assert methods(env) == ["getWebhookInfo", "getWebhookInfo"]
    assert env.ssm_calls == []


@pytest.mark.parametrize(
    "info",
    [
        {"url": "https://other.example.com/", "allowed_updates": UPDATES},
        {"url": URL, "allowed_updates": ["message"]},
        {"url": URL},
        {"url": URL, "allowed_updates": UPDATES + ["edited_message"]},
    ],
)
def test_verification_mismatch_fails(env, info, capsys):
    env.info = info
    env.ignore_set = True
    assert stw.main([]) == 1
    assert "getWebhookInfo mismatch" in capsys.readouterr().err


@pytest.mark.parametrize(
    "failure",
    [
        {"ok": False, "description": f"bad {TOKEN} {SECRET}"},
        b"not json",
        [],
        urllib.error.URLError(f"cannot reach {TOKEN} {SECRET}"),
        urllib.error.HTTPError(
            f"https://api.telegram.org/bot{TOKEN}/setWebhook",
            400, "Bad Request", {},
            io.BytesIO(json.dumps({"ok": False, "description": f"{TOKEN} {SECRET}"}).encode()),
        ),
        TimeoutError(f"{TOKEN} {SECRET}"),
    ],
)
def test_set_webhook_failure_exits_nonzero_without_leaking(env, failure, capsys):
    env.failures["setWebhook"] = failure
    assert stw.main([]) == 1
    output = capsys.readouterr()
    assert "setWebhook" in output.err
    assert TOKEN not in output.out + output.err
    assert SECRET not in output.out + output.err
    assert methods(env) == ["getWebhookInfo", "setWebhook"]


def test_unconfirmed_set_webhook_fails(env):
    env.set_result = False
    assert stw.main([]) == 1


@pytest.mark.parametrize(
    "secret",
    [
        {"Type": "SecureString", "Value": ""},
        {"Type": "SecureString", "Value": "invalid secret!"},
        {"Type": "String", "Value": SECRET},
        {},
    ],
)
def test_invalid_secret_prevents_update(env, secret, capsys):
    env.secret = secret
    assert stw.main([]) == 1
    assert env.calls == []
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err


def test_ssm_failure_prevents_update_and_hides_details(env, capsys):
    env.failures["ssm"] = RuntimeError(f"{SECRET} {TOKEN}")
    assert stw.main([]) == 1
    assert env.calls == []
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err
    assert TOKEN not in output.out + output.err


@pytest.mark.parametrize("url", ["", "http://example.com/", "https://", "https://user:pass@example.com/"])
def test_invalid_url_prevents_update(env, url):
    env.outputs["lambda_function_url"] = url
    assert stw.main([]) == 1
    assert env.calls == []


def test_terraform_failure_prevents_update(env, capsys):
    env.failures["terraform"] = subprocess.CalledProcessError(1, "terraform", stderr=SECRET)
    assert stw.main([]) == 1
    assert env.calls == []
    output = capsys.readouterr()
    assert "lambda_function_url" in output.err
    assert SECRET not in output.out + output.err


def test_missing_token_prevents_update(env, monkeypatch):
    monkeypatch.setattr(
        stw.commands, "resolve_bot_token",
        lambda factory: (_ for _ in ()).throw(stw.commands.CommandMenuError("missing")),
    )
    assert stw.main([]) == 1
    assert env.calls == []


@pytest.mark.parametrize(
    "ref,event",
    [
        ("refs/pull/1/merge", "pull_request"),
        ("refs/heads/main", "pull_request"),
        ("refs/heads/feature", "workflow_dispatch"),
    ],
)
def test_other_actions_runs_cannot_update_webhook(env, monkeypatch, ref, event):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REF", ref)
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    assert stw.main([]) == 1
    assert env.calls == [] and env.ssm_calls == [] and env.terraform_calls == []


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_main_actions_deploy_can_update_webhook(env, monkeypatch, event):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    assert stw.main([]) == 0
    assert "setWebhook" in methods(env)


def workflow_steps() -> dict[str, str]:
    text = (REPO_ROOT / ".github/workflows/terraform.yml").read_text()
    steps = {}
    for block in text.split("\n      - name: ")[1:]:
        steps[block.splitlines()[0]] = block
    return steps


def test_workflow_registers_webhook_only_after_main_apply():
    steps = workflow_steps()
    names = list(steps)
    block = steps["Register Telegram webhook"]
    assert names.index("Terraform apply") < names.index("Post-apply health check")
    assert names.index("Post-apply health check") < names.index("Setup Python for Telegram configuration")
    assert names.index("Setup Python for Telegram configuration") < names.index("Register Telegram webhook")
    for name in ("Register Telegram webhook", "Setup Python for Telegram configuration"):
        conditions = [line.strip() for line in steps[name].splitlines() if line.strip().startswith("if:")]
        assert conditions == [f"if: {CONDITION}"]
    assert "bash scripts/set_telegram_webhook.sh" in block
    assert "TELEGRAM_BOT_TOKEN: " + "$" + "{{ secrets.TELEGRAM_BOT_TOKEN }}" in block
    assert "set -euo pipefail" in block
    assert "continue-on-error" not in block
    assert sum("set_telegram_webhook" in step for step in steps.values()) == 1


def make_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


@pytest.mark.parametrize("exit_code", [0, 7])
def test_workflow_step_propagates_webhook_script_failure(tmp_path: Path, exit_code: int):
    block = workflow_steps()["Register Telegram webhook"]
    body = "\n".join(line[10:] for line in block.split("        run: |\n", 1)[1].splitlines())
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (tmp_path / "scripts").mkdir()
    make_executable(bindir / "python", "#!/bin/sh\nexit 0\n")
    (tmp_path / "scripts/set_telegram_webhook.sh").write_text(f"exit {exit_code}\n")
    result = subprocess.run(
        ["/bin/bash", "-e", "-c", body],
        cwd=tmp_path,
        env={"PATH": f"{bindir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == exit_code


@pytest.mark.parametrize("exit_code", [0, 3])
def test_wrapper_passes_arguments_and_exit_code(tmp_path: Path, exit_code: int):
    fake = tmp_path / "python"
    log = tmp_path / "args"
    make_executable(
        fake,
        '#!/bin/sh\nif [ "$1" = "-c" ]; then exit 0; fi\n'
        f'printf "%s\\n" "$@" > "{log}"\nexit {exit_code}\n',
    )
    result = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "scripts/set_telegram_webhook.sh"), "--dry-run"],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHON": str(fake)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == exit_code
    assert log.read_text().splitlines() == [str(SCRIPT_PATH), "--dry-run"]


@pytest.mark.parametrize("name", ["README.md", "AGENTS.md"])
def test_documentation_uses_repository_webhook_configuration(name: str):
    content = (REPO_ROOT / name).read_text(encoding="utf-8")
    assert "config/telegram_webhook.json" in content
    assert "bash scripts/set_telegram_webhook.sh" in content
    assert "getWebhookInfo" in content
    assert not any(
        "curl" in line and "api.telegram.org" in line and "setWebhook" in line
        for line in content.splitlines()
    )
