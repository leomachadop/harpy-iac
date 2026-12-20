# HarpyBot

Serverless AWS proxy for the **HarpyBot** Telegram bot: it intercepts messages through
the webhook, validates allowed users **dynamically** (SSM Parameter Store), powers on the
home PC on demand via the **Tuya Cloud API (Smart Life)** when it is off, and enqueues
the message in **Amazon SQS** for the local (Windows) agent to consume.

- **Cost:** US$ 0.00 — every resource fits in the **AWS Always Free** tier.
- **IaC:** Terraform, structured under [`infra/`](infra/).
- **Runtime:** AWS Lambda **Python 3.13**, using only the standard library + `boto3` (built-in).
- **Endpoint:** Lambda Function URL (`authorization_type = "NONE"`), no API Gateway.

## Architecture

```
Telegram
   │  POST + X-Telegram-Bot-Api-Secret-Token header
   ▼
Lambda Function URL (authorization_type = NONE — no API Gateway)
   │
   ▼
Lambda harpy-bot-webhook (python3.13, 128 MB, outside VPC)
   ├─ SSM  /harpy-bot/telegram-webhook-secret  (SecureString) → validates origin (403 if invalid)
   ├─ SSM  /harpy-bot/allowed-users            (String, JSON) → allowlist by from.id, 60s cache
   ├─ SSM  /harpy-bot/group-profiles           (String, JSON) → optional supergroup → profile map, 60s cache
   ├─ PARTNER_CHAT_ID (optional env var)       → partner private chat → profile "partner"
   ├─ Tuya Cloud API (Western America, HMAC-SHA256)
   │    ├─ switch_1 == false → turns the PC on + notifies on Telegram (~30s)
   │    └─ /stop reads switch_1 only (never turns the PC on)
   ├─ Telegram Bot API (sendMessage) — power-on notice when the PC was off; /stop ack
   ├─ SQS  harpy-bot-queue (Standard) — versioned payload v=1
   └─ SQS  harpy-bot-control-queue (Standard) — out-of-band /stop control payload v=1
                                        │
                                        ▼
                      Local agent (Windows) — SQS consumer + control listener
```

## Repository structure

```
README.md                         # this guide
AGENTS.md                         # detailed documentation (architecture, conventions and operations)
pytest.ini                        # pytest configuration
requirements-dev.txt              # test-only dependencies (pytest, boto3)
infra/
  main.tf                         # terraform + AWS provider + default_tags
  variables.tf                    # input variables (with validations)
  sqs.tf                          # harpy-bot-queue + harpy-bot-control-queue
  ssm.tf                          # SSM parameters (allowlist + webhook secret)
  iam.tf                          # Lambda role and least-privilege policy
  lambda.tf                       # Lambda, log group (7 days), Function URL and permissions
  outputs.tf                      # Function URL, queue URL, parameter names, etc.
  .terraform.lock.hcl             # provider lock file (versioned)
  terraform.tfvars.example        # local variables example with placeholders
src/webhook/
  handler.py                      # entrypoint handler.lambda_handler
  users_store.py                  # SSM parameter TTL cache + dynamic allowlist
  tuya_client.py                  # Tuya client (HMAC-SHA256, token, switch_1)
  tests/                          # unit tests (pytest) with fakes, no network/AWS
.github/workflows/terraform.yml   # CI: fmt, validate, pytest and plan on PRs to main
```

## Business rules (summary)

1. **Origin:** the `X-Telegram-Bot-Api-Secret-Token` header is compared against the secret
   at `/harpy-bot/telegram-webhook-secret`. Invalid or missing → `403 Forbidden`.
2. **Dynamic allowlist by `from.id` and partner routing:** read from
   `/harpy-bot/allowed-users` (JSON) with a 60-second cache. `from.id` not in the JSON
   → silently ignored with `200 OK`, except for the configured partner private chat.
   - `group` / `supergroup` mapped in the optional `/harpy-bot/group-profiles`
     (e.g. a private forum mapped to `admin`) → mapped profile, only for senders whose
     own allowlist profile matches it; other allowlisted senders are ignored.
   - other `group` / `supergroup` (for allowlisted users) → profile `casa`.
   - `private` chat matching the optional `PARTNER_CHAT_ID` → profile `partner`.
   - other `private` chats → profile equals the value in the JSON (`admin`, `guest`,
     `partner`, `casa`, etc.).
3. **Filter:** only updates with `message.text` are processed. Photos, stickers,
   `callback_query`, `edited_message`, etc. → `200 OK` with no side effects. Forum topic
   messages (supergroups with topics) are regular messages; `message_thread_id` is
   passed through in the SQS payload and the power-on notice is sent in the same topic.
4. **Tuya:** checks `switch_1`; if `false`, turns the device on and sends a Telegram
   message saying the PC is powering on (~30s). If `true`, no notice is sent.
5. **SQS:** always enqueues the versioned payload (even if Tuya/Telegram fail).
6. **Stop commands:** `/stop` and `/cancel` (current chat/topic) and `/stop all` (admin
   profile only) skip the Tuya power-on, read `switch_1` without turning it on (PC off →
   “Nothing is running right now.” without enqueueing), send a versioned control payload to
   `harpy-bot-control-queue` and acknowledge in the topic. Without
   `SQS_CONTROL_QUEUE_URL` they fall back to the legacy enqueue.
7. **Errors and privacy:** every exception is caught and logged with only its type +
   status code (never message text, tokens or secrets). The Lambda always replies
   `200 OK` to Telegram, except for an invalid secret (`403`).

### SQS payload (`v = 1`)

```json
{
  "v": 1,
  "profile": "casa",
  "chat_id": 123,
  "chat_type": "supergroup",
  "from_id": 456,
  "message_id": 789,
  "message_thread_id": 42,
  "text": "...",
  "raw_update": {}
}
```

`message_thread_id` is `null` for private chats, regular groups and the forum General
topic, and a positive integer for forum topic messages.

## Dynamic allowlist in SSM

Parameter `/harpy-bot/allowed-users` (`String`, `Standard` tier), in the format:

```json
{
  "12345678": "admin",
  "87654321": "guest",
  "23456789": "partner"
}
```

Update it without `terraform apply` (the Lambda picks it up within 60s):

```bash
aws ssm put-parameter \
  --name /harpy-bot/allowed-users \
  --type String \
  --value '{"12345678":"admin","87654321":"guest","23456789":"partner"}' \
  --overwrite \
  --region sa-east-1
```

To route the partner's private chat to profile `partner`, set `PARTNER_CHAT_ID` via the
Terraform variable `partner_chat_id` (`TF_VAR_partner_chat_id`, local
`infra/terraform.tfvars`, or the GitHub secret `PARTNER_CHAT_ID`). Leave it empty to
disable partner routing. It only applies to `private` chats; household `group` /
`supergroup` chats still resolve to `casa`. Never commit the real Telegram chat ID.

### Supergroup routing map in SSM

Parameter `/harpy-bot/group-profiles` (`String`, `Standard` tier, default `{}`) maps
specific group/supergroup chat IDs to a profile (`admin`, `guest`, `casa` or `partner`).
Unmapped groups keep the `casa` fallback. A group mapped to a non-casa profile only
serves senders whose own allowlist profile matches it (for example, a private forum
mapped to `admin` is served only by users whose `/harpy-bot/allowed-users` value is
`admin`). Update it without `terraform apply` (the Lambda picks it up within 60s):

```bash
aws ssm put-parameter \
  --name /harpy-bot/group-profiles \
  --type String \
  --value '{"-1001234567890":"admin"}' \
  --overwrite \
  --region sa-east-1
```

## GitHub configuration

| Type | Name | Purpose |
|---|---|---|
| Variable | `AWS_REGION` | AWS region (default `sa-east-1`). |
| Variable | `TUYA_BASE_URL` | Tuya Western America endpoint (`https://openapi.tuyaus.com`). |
| Secret | `AWS_ACCESS_KEY_ID` | AWS credential for `terraform plan` in CI. |
| Secret | `AWS_SECRET_ACCESS_KEY` | AWS credential for `terraform plan` in CI. |
| Secret | `TELEGRAM_BOT_TOKEN` | Bot token (BotFather). |
| Secret | `TELEGRAM_WEBHOOK_SECRET` | `setWebhook` `secret_token`, validated in the header. |
| Secret | `TUYA_CLIENT_ID` | Tuya IoT project Access ID. |
| Secret | `TUYA_CLIENT_SECRET` | Tuya IoT project Access Secret. |
| Secret | `TUYA_DEVICE_ID` | Tuya device ID that powers on the PC (`switch_1`). |
| Secret | `ALLOWED_USERS_JSON` | Initial allowlist: `{"<from.id>":"<profile>"}`. |
| Secret | `PARTNER_CHAT_ID` | Optional Telegram chat_id of the partner private chat routed to `partner`. |

```bash
gh variable set AWS_REGION --body "sa-east-1" --repo <owner>/<repo>
gh variable set TUYA_BASE_URL --body "https://openapi.tuyaus.com" --repo <owner>/<repo>
gh secret set TELEGRAM_BOT_TOKEN --repo <owner>/<repo>
gh secret set TELEGRAM_WEBHOOK_SECRET --repo <owner>/<repo>
gh secret set PARTNER_CHAT_ID --repo <owner>/<repo>
```

> Never commit real values: `.env`, `*.tfvars` and `*.tfstate*` are in `.gitignore`.
> Use [`infra/terraform.tfvars.example`](infra/terraform.tfvars.example) as a local
> template with placeholders.

## Deploy

Prerequisites: Terraform ≥ 1.9, AWS credentials allowed to create Lambda, Function URL,
SQS, SSM, IAM and CloudWatch Logs, a Tuya project (Western America) and a Telegram bot.

```bash
export TF_VAR_telegram_bot_token="<token>"
export TF_VAR_telegram_webhook_secret="<secret>"
export TF_VAR_tuya_client_id="<access-id>"
export TF_VAR_tuya_client_secret="<access-secret>"
export TF_VAR_tuya_device_id="<device-id>"
export TF_VAR_allowed_users_json='{"12345678":"admin"}'
# Optional: partner private chat routed to profile "partner" (empty disables it)
export TF_VAR_partner_chat_id="<partner-telegram-chat-id>"
# Optional (defaults): TF_VAR_aws_region=sa-east-1, TF_VAR_tuya_base_url=https://openapi.tuyaus.com

terraform -chdir=infra init
terraform -chdir=infra validate
terraform -chdir=infra plan
terraform -chdir=infra apply

terraform -chdir=infra output -raw lambda_function_url
```

Register the Telegram webhook with the Function URL and the same `secret_token`:

```bash
FUNCTION_URL=$(terraform -chdir=infra output -raw lambda_function_url)

curl -sS -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
  -H "Content-Type: application/json" \
  -d "{\"url\":\"${FUNCTION_URL}\",\"secret_token\":\"<TELEGRAM_WEBHOOK_SECRET>\",\"allowed_updates\":[\"message\"]}"

curl -sS "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getWebhookInfo"
```

Inspect the queue (note: `receive-message` consumes the message):

```bash
aws sqs receive-message \
  --queue-url "$(terraform -chdir=infra output -raw sqs_queue_url)" \
  --wait-time-seconds 10 --max-number-of-messages 1 --region sa-east-1
```

## Local tests

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
.venv/bin/python -m pip install -r requirements-dev.txt       # Linux/macOS
.venv/Scripts/python -m pytest                                # 146 tests, no network/AWS
```

## CI/CD

The workflow [`.github/workflows/terraform.yml`](.github/workflows/terraform.yml) runs on
PRs to `main`: `pytest` (Python 3.13), `terraform fmt -check -recursive`,
`terraform init`, `terraform validate` and `terraform plan`, using the Variables/Secrets
listed above.

## Next steps

- Implement the **local (Windows) agent** that consumes `harpy-bot-queue` with long
  polling and handles the `v=1` payload.
- Test the real Telegram message flow (including the PC-off path → power on + notice).

For architecture details, zero-cost constraints and development conventions, see
**[AGENTS.md](AGENTS.md)**.
