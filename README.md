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
   ├─ SSM  /harpy-bot/telegram-webhook-secret  (SecureString) → validates Telegram origin (403 if invalid)
   ├─ SSM  /harpy-bot/allowed-users            (String, JSON) → allowlist by from.id, 60s cache
   ├─ SSM  /harpy-bot/group-profiles           (String, JSON) → optional supergroup → profile map, 60s cache
   ├─ SSM  /harpy-bot/power-api-token          (SecureString) → Bearer auth for /power/* (hmac.compare_digest)
   ├─ SSM  /harpy-bot/power-state              (String, JSON) → active_request_id/status/requested_at/cancelled_at/updated_at
   ├─ Telegram webhook route (secret header only) + /power/* routes (Bearer only, never crossed)
   ├─ PARTNER_CHAT_ID (optional env var)       → partner private chat → profile "partner"
   ├─ Tuya Cloud API (Western America, HMAC-SHA256)
   │    ├─ switch_1 == false → turns the PC on + notifies on Telegram (~30s)
   │    └─ /pcoff reads switch_1 only; delayed switch_1=false is sent by the consumer Lambda
   ├─ Telegram Bot API (sendMessage) — power-on notice, /stop, /pcoff and /pccancel replies
   ├─ SQS  harpy-bot-queue (Standard) — versioned payload v=1
   ├─ SQS  harpy-bot-control-queue (Standard) — stop_all / pc_off / pc_cancel payloads
   └─ SQS  harpy-bot-power-delay-queue (Standard, DelaySeconds 1..900)
                                        │
                                        ▼
                 Lambda harpy-bot-power-consumer (delay queue, re-checks power-state,
                 only then Tuya switch_1=false → status completed)
                                        │
                      Local agent (Windows) — SQS consumer + control listener + power_watcher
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
  sqs.tf                          # bot queue + control queue + power delay queue
  ssm.tf                          # SSM parameters (allowlist, webhook secret, power token/state)
  iam.tf                          # webhook + power consumer roles/policies
  lambda.tf                       # webhook Lambda/Function URL + power consumer Lambda/trigger
  outputs.tf                      # Function URL, queue URLs, parameter names, etc.
  .terraform.lock.hcl             # provider lock file (versioned)
  terraform.tfvars.example        # local variables example with placeholders
src/webhook/
  handler.py                      # entrypoint handler.lambda_handler (Telegram + /power/* routes)
  users_store.py                  # SSM parameter TTL cache + dynamic allowlist
  tuya_client.py                  # Tuya client (HMAC-SHA256, token, switch_1 on/off)
  power_store.py                  # /harpy-bot/power-state JSON helpers (SSM)
  power_consumer.py               # delayed switch_1=false consumer Lambda
  tests/                          # unit tests (pytest) with fakes, no network/AWS
.github/workflows/terraform.yml   # CI/CD: pytest, fmt, validate, plan on PRs; plan + apply on push to main / workflow_dispatch
```

## Business rules (summary)

1. **Origin:** the `X-Telegram-Bot-Api-Secret-Token` header is compared against the secret
   at `/harpy-bot/telegram-webhook-secret`. Invalid or missing → `403 Forbidden`. This
   applies only to the Telegram webhook route (`/`); the `/power/*` routes accept only
   `Authorization: Bearer <token>` validated against `/harpy-bot/power-api-token` and
   never accept the Telegram secret (nor does `/` accept a Bearer token).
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
3. **Filter:** updates with `message.text`, a `message.caption`, photos, image
   documents or supported document attachments are processed. Supported documents are
   text files (`.md`, `.markdown`, `.txt`, `.csv`, `.json`) and office files (`.pdf`,
   `.docx`, `.xlsx`, `.xls`, `.pptx`), classified by file extension first and by
   `mime_type` only when the name has no extension. Other media (stickers, `.zip`,
   `.exe`, legacy `.doc`, ...), `callback_query`, `edited_message`, etc. → `200 OK` with
   no side effects (an unsupported document sent with a caption still enqueues the
   caption, without the file). The Lambda never downloads files. Forum topic
   messages (supergroups with topics) are regular messages; `message_thread_id` is
   passed through in the SQS payload and the power-on notice is sent in the same topic.
4. **Tuya:** checks `switch_1`; if `false`, turns the device on and sends a Telegram
   message saying the PC is powering on (~30s). If `true`, no notice is sent.
5. **SQS:** always enqueues the versioned payload (even if Tuya/Telegram fail).
6. **Global stop (`/stop`, `/stop all`, `/cancel`, `/cancel all`) — admin only:**
   sends `{"v":1,"action":"stop_all","request_id":"<uuid>","requested_at":<epoch>,...}`
   to `harpy-bot-control-queue`, without any Tuya call (no wake, no switch read).
   Non-admin profiles get a rejection reply and nothing is enqueued.
7. **Power control (`/pcoff`, `/pccancel`) — admin only, no Tuya wake:**
   - `/pcoff` reads `switch_1`; OFF → “already offline” with nothing enqueued; ON → it
     immediately creates a UUID `request_id`, marks any previous pending request as
     superseded, writes `status: "requested"` to `/harpy-bot/power-state`, enqueues
     `action: "pc_off"` with `ttl_seconds: 60` (never turns the outlet off) and replies
     with a single acknowledgement (the `/pccancel` cancel window on the host is the
     safety net); the worker does not send a second Telegram message on success.
   - `/pccancel` reads `active_request_id` (or a control UUID), writes
     `status: "cancelled"` + `cancelled_at` and enqueues `action: "pc_cancel"` with that id.
8. **Power API routes (`POST /power/schedule-off`, `POST /power/cancel-off`):**
   authenticated only by `Authorization: Bearer <token>` validated in constant time
   (`hmac.compare_digest`) against `/harpy-bot/power-api-token`; the Telegram secret and
   Bearer credentials are never accepted on the other route. `schedule-off` rejects
   (`409`) cancelled/superseded/mismatched/completed requests, sets `status: "scheduled"`
   and sends `{"v":1,"action":"switch_off","request_id":"<uuid>","delay_seconds":180}`
   to the dedicated **`harpy-bot-power-delay-queue`** with `DelaySeconds` (default 180,
   1..900). `cancel-off` marks the matching request `cancelled`. The consumer Lambda
   (`harpy-bot-power-consumer`) re-reads `/harpy-bot/power-state` before sending
   `switch_1 = false`, aborts on cancelled/mismatched/not-scheduled state, then sets
   `status: "completed"`. No energy-consumption reading exists.
9. **Errors and privacy:** every exception is caught and logged with only its type +
   status code (never message text, tokens or secrets). The Telegram route always replies
   `200 OK`, except for an invalid secret (`403`). `/power/*` routes return proper HTTP
   errors (`400/401/404/405/409/500/503`) and never `200` on failure.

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
| Variable | `AWS_REGION` | AWS region (default `sa-east-1`); also the S3 state bucket region. |
| Variable | `TUYA_BASE_URL` | Tuya Western America endpoint (`https://openapi.tuyaus.com`). |
| Variable | `TF_STATE_BUCKET` | Private S3 bucket that stores the Terraform state. |
| Secret | `AWS_ACCESS_KEY_ID` | AWS credential for `terraform plan`/`apply` in CI (needs access to the state bucket). |
| Secret | `AWS_SECRET_ACCESS_KEY` | AWS credential for `terraform plan`/`apply` in CI (needs access to the state bucket). |
| Secret | `TELEGRAM_BOT_TOKEN` | Bot token (BotFather). |
| Secret | `TELEGRAM_WEBHOOK_SECRET` | `setWebhook` `secret_token`, validated in the header. |
| Secret | `TUYA_CLIENT_ID` | Tuya IoT project Access ID. |
| Secret | `TUYA_CLIENT_SECRET` | Tuya IoT project Access Secret. |
| Secret | `TUYA_DEVICE_ID` | Tuya device ID that powers on the PC (`switch_1`). |
| Secret | `ALLOWED_USERS_JSON` | Initial allowlist: `{"<from.id>":"<profile>"}`. |
| Secret | `PARTNER_CHAT_ID` | Optional Telegram chat_id of the partner private chat routed to `partner`. |
| Secret | `POWER_API_TOKEN` | Initial value of `/harpy-bot/power-api-token` (SecureString); same value as `HARPY_POWER_API_TOKEN` on the host `power_watcher`. |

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

Prerequisites: Terraform ≥ 1.10, AWS credentials allowed to create Lambda, Function URL,
SQS, SSM, IAM and CloudWatch Logs, a Tuya project (Western America) and a Telegram bot.

```bash
export TF_VAR_telegram_bot_token="<token>"
export TF_VAR_telegram_webhook_secret="<secret>"
export TF_VAR_tuya_client_id="<access-id>"
export TF_VAR_tuya_client_secret="<access-secret>"
export TF_VAR_tuya_device_id="<device-id>"
export TF_VAR_allowed_users_json='{"12345678":"admin"}'
export TF_VAR_power_api_token="<random-power-api-token-24+-chars>"  # openssl rand -hex 32
# Optional: partner private chat routed to profile "partner" (empty disables it)
export TF_VAR_partner_chat_id="<partner-telegram-chat-id>"
# Optional (defaults): TF_VAR_aws_region=sa-east-1, TF_VAR_tuya_base_url=https://openapi.tuyaus.com

terraform -chdir=infra init -backend-config="bucket=${TF_STATE_BUCKET}" -backend-config="region=sa-east-1"
terraform -chdir=infra validate
terraform -chdir=infra plan
terraform -chdir=infra apply

terraform -chdir=infra output -raw lambda_function_url
terraform -chdir=infra output -raw power_api_base_url   # HARPY_POWER_API_URL for the host watcher
```

Power control parameters (SSM Standard):
- `/harpy-bot/power-api-token` — `SecureString` Bearer token for `POST /power/schedule-off`
  and `POST /power/cancel-off` (constant-time `hmac.compare_digest`). Never commit the
  value; rotate in SSM (`ignore_changes`) and update `HARPY_POWER_API_TOKEN` on the host.
- `/harpy-bot/power-state` — `String` JSON `{active_request_id, status, requested_at,
  cancelled_at, updated_at}` (`status`: `requested | scheduled | cancelled | completed`).

Host/env names shared with `harpy-bot-agent`: `HARPY_POWER_API_URL` (Function URL above),
`HARPY_POWER_API_TOKEN` (same value as `/harpy-bot/power-api-token`), `HARPY_POWER_DIR`
(`/run/harpy-power` inside the worker container), `HARPY_COMPOSE_DIR` /
`HARPY_COMPOSE_FILE`, `HARPY_POWER_ON_API_ERROR` (`continue` default or `abort`) and
`DRY_RUN=1` for safe tests.

### Power control production order

1. Merge and deploy `harpy-bot-agent`, then configure the host `power_watcher` with
   `DRY_RUN=1`.
2. Configure the `/harpy-bot/power-api-token` secret (GitHub secret `POWER_API_TOKEN` /
   `TF_VAR_power_api_token`) and deploy `harpy-iac` (no `apply` from this PR).
3. Run the full `/pcoff` + `/pccancel` + shutdown cycle with `DRY_RUN=1`.
4. Only then remove `DRY_RUN=1` for the first real shutdown.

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

### Remote state (one-time bootstrap)

The Terraform state lives in a private S3 bucket so GitHub Actions can plan and apply
against the real infrastructure. `infra/main.tf` declares a partial `backend "s3"`
(`key = "harpy-iac/terraform.tfstate"`, `encrypt = true`, `use_lockfile = true`); the
bucket name and region are passed at `init` time and never committed.

Do this once, from the machine that holds the current local `infra/terraform.tfstate`:

```bash
export AWS_REGION=sa-east-1
export TF_STATE_BUCKET="<unique-private-bucket-name>"   # e.g. harpy-iac-tfstate-<account-id>

# 1. Create a private bucket (skip if it already exists)
aws s3api create-bucket --bucket "${TF_STATE_BUCKET}" --region "${AWS_REGION}" \
  --create-bucket-configuration LocationConstraint="${AWS_REGION}"
aws s3api put-public-access-block --bucket "${TF_STATE_BUCKET}" \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-versioning --bucket "${TF_STATE_BUCKET}" \
  --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "${TF_STATE_BUCKET}" \
  --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'

# 2. Back up the local state, then migrate it to S3 (answer "yes" to the copy prompt)
cp infra/terraform.tfstate "../harpy-iac-terraform.tfstate.backup-$(date +%Y%m%d%H%M%S)"
terraform -chdir=infra init -migrate-state \
  -backend-config="bucket=${TF_STATE_BUCKET}" \
  -backend-config="region=${AWS_REGION}"

# 3. Confirm the remote state matches the infrastructure
terraform -chdir=infra plan      # expected: No changes.
```

Then add the repository Variable `TF_STATE_BUCKET` in GitHub and make sure the IAM user
used by the GitHub Secrets can read/write the bucket (`s3:ListBucket`, `s3:GetObject`,
`s3:PutObject`, `s3:DeleteObject`). Local commands afterwards use the same backend:

```bash
terraform -chdir=infra init -reconfigure \
  -backend-config="bucket=${TF_STATE_BUCKET}" -backend-config="region=${AWS_REGION}"
```

> Merge to `main` only **after** the migration; otherwise the first automated apply would
> start from an empty state and try to recreate existing resources.

## Local tests

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
.venv/bin/python -m pip install -r requirements-dev.txt       # Linux/macOS
.venv/Scripts/python -m pytest                                # 695 tests, no network/AWS
```

## CI/CD

The workflow [`.github/workflows/terraform.yml`](.github/workflows/terraform.yml) uses the
Variables/Secrets listed above and runs:

- **PR to `main`:** `pytest` (Python 3.15), `terraform fmt -check -recursive`,
  `terraform init` (S3 backend), `terraform validate` and a read-only `terraform plan`
  against the real remote state. PRs never apply.
- **Merge/push to `main`:** the same checks, then `terraform plan -out=tfplan`,
  `terraform apply -auto-approve tfplan` and a post-apply health check (`GET` Function URL
  → `200`, `POST` without secret → `403`).
- **Manual run (`workflow_dispatch`):** same as a push to `main`, or plan only when the
  `plan_only` input is enabled.

Runs are serialized (`concurrency: terraform-aws`, `cancel-in-progress: false`). After the
one-time state migration, merging to `main` is the normal way to deploy.

## Next steps

- Implement the **local (Windows) agent** that consumes `harpy-bot-queue` with long
  polling and handles the `v=1` payload.
- Test the real Telegram message flow (including the PC-off path → power on + notice).

For architecture details, zero-cost constraints and development conventions, see
**[AGENTS.md](AGENTS.md)**.
