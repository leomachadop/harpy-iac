# HarpyBot

This repository holds the AWS layer in front of the HarpyBot Telegram bot: it receives every Telegram update, checks who sent it, turns the home PC on through a Tuya (Smart Life) smart plug when it is off, and drops the message into Amazon SQS, where the local Windows agent picks it up. Everything runs on AWS Lambda, SQS and SSM Parameter Store, described with Terraform in [`infra/`](infra/), and stays within the AWS Always Free tier, so the monthly cost is US$ 0.00.

## How it fits together

```
Telegram ──► Lambda Function URL ──► harpy-bot-webhook
                                      ├─ checks the Telegram secret and the allowlist (SSM)
                                      ├─ turns the PC on via Tuya if it is off
                                      └─ enqueues the message ──► SQS ──► local agent (Windows)

/pcoff, /pccancel ──► control queue ──► local agent ──► /power/* routes ──► delay queue
                                                                          └─► harpy-bot-power-consumer ──► Tuya switch off
```

The webhook Lambda also handles the admin commands `/stop`, `/pcoff` and `/pccancel`, plus `/help` (`/ajuda`, `/start`) for every authorized profile, and exposes two `/power/*` routes that the PC's power watcher calls to schedule or cancel the delayed power cut. It accepts text, captions, photos, image documents and supported document attachments (`.md`, `.markdown`, `.txt`, `.csv`, `.json`, `.pdf`, `.docx`, `.xlsx`, `.xls`, `.pptx`); only attachment metadata is forwarded and the Lambda never downloads files. [AGENTS.md](AGENTS.md) has the full diagram and every rule.

## Repository layout

| Path | What it is |
| --- | --- |
| [`infra/`](infra/) | Terraform code: Lambdas, Function URL, SQS queues, SSM parameters and IAM roles |
| [`src/webhook/`](src/webhook/) | Python code for the webhook and power consumer Lambdas (standard library + `boto3`) |
| [`src/webhook/tests/`](src/webhook/tests/) | Unit tests |
| [`scripts/`](scripts/) | `set_telegram_webhook.sh`: registers the Telegram webhook (`setWebhook`); `set_telegram_commands.sh`: registers the Telegram `/` command menu (`setMyCommands`) |
| [`config/telegram_commands.json`](config/telegram_commands.json) | Command lists shown in the Telegram `/` menu |
| [`config/telegram_webhook.json`](config/telegram_webhook.json) | Update types delivered to the Telegram webhook |
| [`.github/workflows/terraform.yml`](.github/workflows/terraform.yml) | CI/CD workflow: tests and plan on PRs, apply on merge to `main` |
| [AGENTS.md](AGENTS.md) | Full reference: architecture, contracts, operations and conventions |

## Quick start

You need:

- Terraform 1.10 or newer
- AWS credentials allowed to create Lambda, Function URL, SQS, SSM, IAM and CloudWatch Logs resources
- a private S3 bucket for the Terraform remote state (`TF_STATE_BUCKET`; one-time bootstrap in [AGENTS.md](AGENTS.md))
- a Tuya IoT project (Western America data center) linked to the smart plug
- a Telegram bot created with BotFather

Set the secrets as environment variables (or put them in a local, gitignored `infra/terraform.tfvars` based on [`infra/terraform.tfvars.example`](infra/terraform.tfvars.example)):

```bash
export TF_STATE_BUCKET="<state-bucket-name>"
export TF_VAR_telegram_bot_token="<token>"
export TF_VAR_telegram_webhook_secret="<secret>"
export TF_VAR_tuya_client_id="<access-id>"
export TF_VAR_tuya_client_secret="<access-secret>"
export TF_VAR_tuya_device_id="<device-id>"
export TF_VAR_allowed_users_json='{"12345678":"admin"}'
export TF_VAR_power_api_token="$(openssl rand -hex 32)"
```

Then deploy:

```bash
terraform -chdir=infra init -backend-config="bucket=${TF_STATE_BUCKET}" -backend-config="region=sa-east-1"
terraform -chdir=infra validate
terraform -chdir=infra plan
terraform -chdir=infra apply
```

Merging to `main` also deploys automatically through GitHub Actions (see [CI](#ci)); use the local commands for the first deploy or as a break-glass path.

The Telegram webhook is registered automatically after each successful apply and health
check on `main`. To change the subscribed update types, edit
[`config/telegram_webhook.json`](config/telegram_webhook.json) and merge to `main`; it
currently subscribes to `message` and `callback_query`. The deployment reads the Lambda
Function URL from Terraform output and the webhook secret from SSM, sets the webhook on
Telegram, and verifies the result with `getWebhookInfo`. Pending updates are preserved.
A failure makes the deployment fail. Pull requests and plan-only runs do not change the
webhook.

For a first local deploy or a break-glass local deploy, after `terraform apply` run:

```bash
bash scripts/set_telegram_webhook.sh                # apply and verify with getWebhookInfo
bash scripts/set_telegram_webhook.sh --dry-run      # show the planned subscription only
bash scripts/set_telegram_webhook.sh --verify-only  # check the current subscription only
```

Send the bot a message from an allowed user to check that everything works.

Inline button clicks require the worker version that supports `callback_query`
(harpy-bot-agent v2.7.0 or later); these clicks use the same sender allowlist and
chat/profile routing as messages.

The Telegram `/` command menu is registered automatically after each apply on `main`. To register it by hand (for example after changing [`config/telegram_commands.json`](config/telegram_commands.json), the admin users in the allowlist or the groups in the group-profiles map). The admin also gets the full list inside known groups and forum topics:

```bash
bash scripts/set_telegram_commands.sh            # apply and verify with getMyCommands
bash scripts/set_telegram_commands.sh --dry-run  # show the planned calls only
```

## Everyday tasks

**Allow or remove a user.** Edit the allowlist in SSM; the Lambda picks up the change within a minute, with no redeploy:

```bash
aws ssm put-parameter \
  --name /harpy-bot/allowed-users \
  --type String \
  --value '{"12345678":"admin","87654321":"guest","23456789":"partner"}' \
  --overwrite \
  --region sa-east-1
```

**See what is waiting in the queue.** Note that `receive-message` consumes the message it returns:

```bash
aws sqs receive-message \
  --queue-url "$(terraform -chdir=infra output -raw sqs_queue_url)" \
  --wait-time-seconds 10 --max-number-of-messages 1 --region sa-east-1
```

## Tests

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
.venv/bin/python -m pip install -r requirements-dev.txt       # Linux/macOS
.venv/Scripts/python -m pytest                                # Linux/macOS: .venv/bin/python -m pytest
```

The tests use fakes and never touch the network, AWS or Telegram.

## CI

[`.github/workflows/terraform.yml`](.github/workflows/terraform.yml) runs:

- **Pull request to `main`:** unit tests on Python 3.15, `terraform fmt -check -recursive`, `terraform init` with the S3 backend, `validate` and a read-only `plan` against the remote state. PRs never apply.
- **Merge or push to `main`:** the same checks, then `terraform plan -out=tfplan`, `terraform apply -auto-approve tfplan`, a post-apply health check (`GET` Function URL → `200`, `POST` without the secret → `403`), the Telegram webhook registration (`scripts/set_telegram_webhook.sh`), and the Telegram command menu registration (`scripts/set_telegram_commands.sh`).
- **Manual run (`workflow_dispatch`):** same as a push to `main`; enable `plan_only` to stop after the plan.

Runs are serialized, so a PR plan never overlaps a `main` apply. The GitHub Variables and Secrets it uses are listed in [AGENTS.md](AGENTS.md#repository-variables-and-secrets-leomachadopharpy-iac).

## Going further

[AGENTS.md](AGENTS.md) is the complete reference. It covers the architecture in detail, the business and security rules, the SQS payload contracts, the SSM parameters, the GitHub configuration, the remote state bootstrap, the production rollout checklist and the development conventions. Local production deploys follow the [`provision-aws` skill](.claude/skills/provision-aws/SKILL.md).
