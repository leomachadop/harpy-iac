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

The webhook Lambda also handles the admin commands `/stop`, `/pcoff` and `/pccancel`, and exposes two `/power/*` routes that the PC's power watcher calls to schedule or cancel the delayed power cut. [AGENTS.md](AGENTS.md) has the full diagram and every rule.

## Repository layout

| Path | What it is |
| --- | --- |
| [`infra/`](infra/) | Terraform code: Lambdas, Function URL, SQS queues, SSM parameters and IAM roles |
| [`src/webhook/`](src/webhook/) | Python code for the webhook and power consumer Lambdas (standard library + `boto3`) |
| [`src/webhook/tests/`](src/webhook/tests/) | Unit tests |
| [`.github/workflows/terraform.yml`](.github/workflows/terraform.yml) | CI workflow |
| [AGENTS.md](AGENTS.md) | Full reference: architecture, contracts, operations and conventions |

## Quick start

You need:

- Terraform 1.9 or newer
- AWS credentials allowed to create Lambda, Function URL, SQS, SSM, IAM and CloudWatch Logs resources
- a Tuya IoT project (Western America data center) linked to the smart plug
- a Telegram bot created with BotFather

Set the secrets as environment variables (or put them in a local, gitignored `infra/terraform.tfvars` based on [`infra/terraform.tfvars.example`](infra/terraform.tfvars.example)):

```bash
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
terraform -chdir=infra init
terraform -chdir=infra plan
terraform -chdir=infra apply
```

Finally, point the Telegram webhook at the Function URL (`secret_token` must match `TF_VAR_telegram_webhook_secret`):

```bash
FUNCTION_URL=$(terraform -chdir=infra output -raw lambda_function_url)

curl -sS -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
  -H "Content-Type: application/json" \
  -d "{\"url\":\"${FUNCTION_URL}\",\"secret_token\":\"<TELEGRAM_WEBHOOK_SECRET>\",\"allowed_updates\":[\"message\"]}"
```

Send the bot a message from an allowed user to check that everything works.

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

Every pull request to `main` runs [`.github/workflows/terraform.yml`](.github/workflows/terraform.yml): the unit tests on Python 3.13, plus `terraform fmt -check`, `validate` and `plan`. The GitHub Variables and Secrets it uses are listed in [AGENTS.md](AGENTS.md#repository-variables-and-secrets-leomachadopharpy-iac).

## Going further

[AGENTS.md](AGENTS.md) is the complete reference. It covers the architecture in detail, the business and security rules, the SQS payload contracts, the SSM parameters, the GitHub configuration, the production rollout checklist and the development conventions. Local production deploys follow the [`provision-aws` skill](.claude/skills/provision-aws/SKILL.md).
