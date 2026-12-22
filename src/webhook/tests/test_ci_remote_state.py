"""Static checks for the S3 remote state backend and the automated apply workflow.

These tests parse repository files as text (standard library only, no network/AWS)
so configuration drift in the CI deploy flow is caught by the unit test suite.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MAIN_TF = REPO_ROOT / "infra" / "main.tf"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "terraform.yml"

# Latest major versions whose action.yml declares "runs.using: node24".
NODE24_ACTIONS = {
    "actions/checkout": 7,
    "actions/setup-python": 7,
    "hashicorp/setup-terraform": 4,
}

EXISTING_VARIABLES = ("AWS_REGION", "TUYA_BASE_URL")
EXISTING_SECRETS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
    "TUYA_CLIENT_ID",
    "TUYA_CLIENT_SECRET",
    "TUYA_DEVICE_ID",
    "ALLOWED_USERS_JSON",
    "PARTNER_CHAT_ID",
    "POWER_API_TOKEN",
)
TF_VAR_MAPPING = {
    "TF_VAR_tuya_base_url": "vars.TUYA_BASE_URL",
    "TF_VAR_telegram_bot_token": "secrets.TELEGRAM_BOT_TOKEN",
    "TF_VAR_telegram_webhook_secret": "secrets.TELEGRAM_WEBHOOK_SECRET",
    "TF_VAR_tuya_client_id": "secrets.TUYA_CLIENT_ID",
    "TF_VAR_tuya_client_secret": "secrets.TUYA_CLIENT_SECRET",
    "TF_VAR_tuya_device_id": "secrets.TUYA_DEVICE_ID",
    "TF_VAR_allowed_users_json": "secrets.ALLOWED_USERS_JSON",
    "TF_VAR_partner_chat_id": "secrets.PARTNER_CHAT_ID",
    "TF_VAR_power_api_token": "secrets.POWER_API_TOKEN",
}


@pytest.fixture(scope="module")
def main_tf() -> str:
    return MAIN_TF.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _block(text: str, header: str) -> str:
    """Return the body of the first brace block whose header matches."""
    start = text.index(header)
    open_brace = text.index("{", start)
    depth = 0
    for index in range(open_brace, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace + 1 : index]
    raise AssertionError(f"unterminated block: {header}")


def _yaml_section(text: str, key: str) -> str:
    """Return the indented lines that follow a top-level YAML key."""
    lines = text.splitlines()
    start = lines.index(key)
    body = []
    for line in lines[start + 1 :]:
        if line and not line.startswith(" "):
            break
        body.append(line)
    return "\n".join(body)


def _steps(workflow: str) -> list[tuple[str, str]]:
    """Split the workflow into (step name, step text) pairs."""
    steps = []
    for part in re.split(r"\n(?=      - name: )", workflow)[1:]:
        name = part.splitlines()[0].split("- name:", 1)[1].strip()
        steps.append((name, part))
    return steps


def _step(workflow: str, name: str) -> str:
    matches = [text for step_name, text in _steps(workflow) if step_name == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}, got {len(matches)}"
    return matches[0]


def _if_condition(step: str) -> str:
    match = re.search(r"^\s+if:\s*(.+)$", step, re.MULTILINE)
    return match.group(1).strip() if match else ""


# --------------------------------------------------------------------------- infra/main.tf


def test_required_version_supports_s3_lockfiles(main_tf: str) -> None:
    match = re.search(r'required_version\s*=\s*">=\s*(\d+)\.(\d+)\.(\d+)"', main_tf)
    assert match, "required_version must be a >= constraint"
    assert tuple(int(part) for part in match.groups()) >= (1, 10, 0)


def test_s3_backend_is_partial_and_encrypted_with_native_lockfile(main_tf: str) -> None:
    backend = _block(main_tf, 'backend "s3"')
    assert re.search(r'key\s*=\s*"harpy-iac/terraform\.tfstate"', backend)
    assert re.search(r"encrypt\s*=\s*true", backend)
    assert re.search(r"use_lockfile\s*=\s*true", backend)
    # bucket and region come from -backend-config so the bucket name stays out of git.
    assert not re.search(r"^\s*bucket\s*=", backend, re.MULTILINE)
    assert not re.search(r"^\s*region\s*=", backend, re.MULTILINE)
    assert "dynamodb" not in backend.lower()


def test_backend_does_not_use_paid_lock_table() -> None:
    for tf_file in (REPO_ROOT / "infra").glob("*.tf"):
        assert "dynamodb_table" not in tf_file.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- triggers


def test_workflow_triggers_on_pr_push_and_dispatch(workflow: str) -> None:
    triggers = _yaml_section(workflow, "on:")
    assert re.search(r"^  pull_request:\n    branches:\n      - main$", triggers, re.MULTILINE)
    assert re.search(r"^  push:\n    branches:\n      - main$", triggers, re.MULTILINE)
    assert re.search(r"^  workflow_dispatch:$", triggers, re.MULTILINE)
    assert re.search(
        r"^      plan_only:\n(?:.*\n)*?        type: boolean\n        default: false$",
        triggers,
        re.MULTILINE,
    )


def test_concurrency_serializes_without_cancelling(workflow: str) -> None:
    concurrency = _yaml_section(workflow, "concurrency:")
    assert re.search(r"^  group: terraform-aws$", concurrency, re.MULTILINE)
    assert re.search(r"^  cancel-in-progress: false$", concurrency, re.MULTILINE)


def test_permissions_stay_read_only(workflow: str) -> None:
    assert re.search(r"^permissions:\n  contents: read$", workflow, re.MULTILINE)


# --------------------------------------------------------------------------- variables and secrets


@pytest.mark.parametrize("name", EXISTING_VARIABLES)
def test_existing_variable_names_are_preserved(workflow: str, name: str) -> None:
    assert f"vars.{name}" in workflow


def test_new_state_bucket_variable_uses_same_naming_pattern(workflow: str) -> None:
    assert "TF_STATE_BUCKET: ${{ vars.TF_STATE_BUCKET }}" in workflow
    assert '-backend-config="bucket=${TF_STATE_BUCKET}"' in workflow
    assert '-backend-config="region=${AWS_REGION}"' in workflow


@pytest.mark.parametrize("name", EXISTING_SECRETS)
def test_existing_secret_names_are_preserved(workflow: str, name: str) -> None:
    assert f"secrets.{name}" in workflow


@pytest.mark.parametrize(("tf_var", "source"), sorted(TF_VAR_MAPPING.items()))
def test_tf_var_mapping_is_preserved(workflow: str, tf_var: str, source: str) -> None:
    expected = f"  {tf_var}: " + "${{ " + source + " }}"
    assert expected in workflow.splitlines()


def test_aws_credentials_are_passed_from_secrets(workflow: str) -> None:
    assert "AWS_ACCESS_KEY_ID: ${{ secrets.AWS_ACCESS_KEY_ID }}" in workflow
    assert "AWS_SECRET_ACCESS_KEY: ${{ secrets.AWS_SECRET_ACCESS_KEY }}" in workflow


def test_aws_region_defaults_to_sa_east_1(workflow: str) -> None:
    assert "AWS_REGION: ${{ vars.AWS_REGION || 'sa-east-1' }}" in workflow
    assert "TF_VAR_aws_region: ${{ vars.AWS_REGION || 'sa-east-1' }}" in workflow


def test_no_unexpected_github_names_are_referenced(workflow: str) -> None:
    used_vars = set(re.findall(r"vars\.([A-Z0-9_]+)", workflow))
    used_secrets = set(re.findall(r"secrets\.([A-Z0-9_]+)", workflow))
    assert used_vars == set(EXISTING_VARIABLES) | {"TF_STATE_BUCKET"}
    assert used_secrets == set(EXISTING_SECRETS)


def test_group_profiles_secret_is_not_required(workflow: str) -> None:
    # group_profiles_json defaults to "{}" and ignores changes; an empty secret
    # would fail the JSON object validation, so it must not be mapped.
    assert "GROUP_PROFILES_JSON" not in workflow
    assert "TF_VAR_group_profiles_json:" not in workflow
    variables = (REPO_ROOT / "infra" / "variables.tf").read_text(encoding="utf-8")
    group_profiles = _block(variables, 'variable "group_profiles_json"')
    assert re.search(r'default\s*=\s*"\{\}"', group_profiles)


# --------------------------------------------------------------------------- apply gating


def test_apply_never_runs_on_pull_request(workflow: str) -> None:
    apply_steps = [text for _, text in _steps(workflow) if "terraform apply" in text]
    assert len(apply_steps) == 1
    condition = _if_condition(apply_steps[0])
    assert "github.event_name == 'push'" in condition
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "!inputs.plan_only" in condition
    assert "pull_request" not in condition
    assert "github.ref == 'refs/heads/main'" in condition
    assert "terraform apply -input=false -no-color -auto-approve tfplan" in apply_steps[0]


def test_push_trigger_is_limited_to_main(workflow: str) -> None:
    # "push" can only mean main because the push trigger filters branches: [main].
    triggers = _yaml_section(workflow, "on:")
    push_section = triggers.split("  push:\n", 1)[1].split("  workflow_dispatch:", 1)[0]
    assert push_section.strip() == "branches:\n      - main"


def test_manual_runs_from_other_branches_fail(workflow: str) -> None:
    step = _step(workflow, "Require main for manual runs")
    assert _if_condition(step) == "github.event_name == 'workflow_dispatch' && github.ref != 'refs/heads/main'"
    assert "exit 1" in step


def test_saved_plan_runs_only_outside_pull_requests(workflow: str) -> None:
    step = _step(workflow, "Terraform plan (saved)")
    assert _if_condition(step) == "github.event_name != 'pull_request'"
    assert "-out=tfplan" in step


def test_pull_request_plan_is_read_only_and_needs_remote_state(workflow: str) -> None:
    step = _step(workflow, "Terraform plan (pull request)")
    condition = _if_condition(step)
    assert "github.event_name == 'pull_request'" in condition
    assert "steps.backend.outputs.use_s3 == 'true'" in condition
    assert "-lock=false" in step
    assert "apply" not in step


def test_missing_state_bucket_fails_outside_pull_requests(workflow: str) -> None:
    step = _step(workflow, "Check remote state configuration")
    assert '"${GITHUB_EVENT_NAME}" = "pull_request"' in step
    assert "::error" in step
    assert "exit 1" in step
    assert "-backend=false" in _step(workflow, "Terraform init (no backend, validation only)")
    assert "steps.backend.outputs.use_s3 == 'true'" in _if_condition(
        _step(workflow, "Terraform init (S3 remote state)")
    )


def test_terraform_job_waits_for_pytest(workflow: str) -> None:
    assert re.search(r"^    needs: pytest$", workflow, re.MULTILINE)


def test_post_apply_health_check_follows_apply(workflow: str) -> None:
    names = [name for name, _ in _steps(workflow)]
    assert names.index("Post-apply health check") > names.index("Terraform apply")
    step = _step(workflow, "Post-apply health check")
    condition = _if_condition(step)
    assert "github.event_name == 'push'" in condition
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "!inputs.plan_only" in condition
    assert "terraform output -raw lambda_function_url" in step
    assert "probe GET 200" in step
    assert "probe POST 403" in step


# --------------------------------------------------------------------------- actions runtime


def test_every_action_runs_on_node24(workflow: str) -> None:
    uses = re.findall(r"uses:\s*(\S+)", workflow)
    assert uses, "workflow must use actions"
    for action in uses:
        name, _, version = action.partition(chr(64))
        assert name in NODE24_ACTIONS, f"unverified action runtime: {action}"
        match = re.fullmatch(r"v(\d+)(?:\.\d+\.\d+)?", version)
        assert match, f"unexpected version format: {action}"
        assert int(match.group(1)) >= NODE24_ACTIONS[name], f"Node 20 action: {action}"


def test_pytest_runs_on_latest_working_python(workflow: str) -> None:
    assert 'python-version: "3.15"' in workflow
