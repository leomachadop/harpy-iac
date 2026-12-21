# HarpyBot — Infrastructure (`harpy-iac`)

Serverless AWS proxy for the `@HarpyBot` Telegram bot. The Lambda intercepts messages
through the webhook, validates allowed users **dynamically** (SSM Parameter Store),
powers on the home PC on demand via the **Tuya Cloud API (Smart Life)** when it is off,
and enqueues the message in **Amazon SQS** for the local (Windows) agent to consume.

## Architecture

```
Telegram (@HarpyBot)
   │  POST + X-Telegram-Bot-Api-Secret-Token header
   ▼
Lambda Function URL (authorization_type = NONE — no API Gateway)
   │
   ▼
Lambda harpy-bot-webhook (python3.13, 128 MB, outside VPC)
   ├─ SSM Parameter Store (Standard)
   │    ├─ /harpy-bot/telegram-webhook-secret  (SecureString) → validates the header (403 if invalid)
   │    ├─ /harpy-bot/allowed-users            (String, JSON) → dynamic allowlist, 60s cache
   │    └─ /harpy-bot/group-profiles           (String, JSON) → optional chat_id → profile map, 60s cache
   ├─ PARTNER_CHAT_ID (optional env var) → partner private chat routed to profile "partner"
   ├─ Tuya Cloud API (Western America, HMAC-SHA256)
   │    └─ switch_1 == false → turns the PC on + notifies on Telegram (~30s)
   ├─ Telegram Bot API (sendMessage) — power-on notice when the PC was off; /stop ack
   ├─ SQS harpy-bot-queue (Standard) — versioned payload v=1
   └─ SQS harpy-bot-control-queue (Standard) — out-of-band /stop control payload v=1
                                        │
                                        ▼
                      Local agent (Windows) — SQS consumer + control listener
```

### Repository structure

```
README.md                         # overview and quick-start guide
AGENTS.md                         # this document (architecture, conventions and operations)
pytest.ini                        # pytest configuration
requirements-dev.txt              # test-only dependencies (pytest, boto3)
infra/
  main.tf                         # terraform + AWS provider + default_tags
  variables.tf                    # input variables (with validations)
  sqs.tf                          # harpy-bot-queue + harpy-bot-control-queue
  ssm.tf                          # SSM parameters (allowlist + webhook secret)
  iam.tf                          # Lambda role and least-privilege policy
  lambda.tf                       # Lambda, log group (7 days), Function URL and permissions
  outputs.tf                      # Function URL, queue URLs, parameter names, etc.
  .terraform.lock.hcl             # provider lock file (versioned)
  terraform.tfvars.example        # local variables example with placeholders
src/webhook/
  handler.py                      # entrypoint handler.lambda_handler
  users_store.py                  # SSM parameter TTL cache + dynamic allowlist
  tuya_client.py                  # Tuya client (HMAC-SHA256, token, switch_1)
  tests/                          # unit tests (pytest) with fakes, no network/AWS
.github/workflows/terraform.yml   # CI: fmt, validate, pytest and plan on PRs to main
```

## Mandatory cost constraints (US$ 0.00 — AWS Always Free)

These constraints **must not be broken** without an explicit cost review:

- **Never use API Gateway** — the endpoint is a Lambda Function URL with
  `authorization_type = "NONE"`.
- **Never use AWS Secrets Manager** — configuration/secrets live in the SSM Parameter
  Store **Standard** tier (`String` / `SecureString`).
- **No VPC and no NAT Gateway** — the Lambda runs outside a VPC.
- **SQS Standard** `harpy-bot-queue` (no FIFO; 20s long polling on the consumer) and
  `harpy-bot-control-queue` (out-of-band `/stop`, 60s retention, 30s visibility).
- **CloudWatch Log Group with at most 7 days retention** (`log_retention_days` is validated
  to `1..7`).
- **Lambda Python 3.13** using only the standard library (`urllib`, `hmac`, `hashlib`,
  `json`, etc.) + `boto3` (built into the runtime). Do not add layers/external
  dependencies to the runtime.
- **No extra paid resources**: no X-Ray, Provisioned Concurrency, WAF, KMS CMK, or an S3
  remote backend (Terraform state is local; never version `*.tfstate`).
- **Configurable AWS region** via `aws_region` (default `sa-east-1`).

## Webhook Lambda (`src/webhook/`)

Files:

- `handler.py` — orchestrates origin validation, message filtering, allowlist, Tuya,
  Telegram notice and SQS enqueueing.
- `users_store.py` — `CachedParameter` (in-memory TTL cache for a single SSM parameter)
  and `UsersStore` (dynamic allowlist and profile resolution).
- `tuya_client.py` — `TuyaClient` with the official HMAC-SHA256 signature, token cache and
  `switch_1` read/command.

### Business and security rules

1. **Origin validation** — the `X-Telegram-Bot-Api-Secret-Token` header is compared in
   constant time (`hmac.compare_digest`) against the value at
   `/harpy-bot/telegram-webhook-secret` in SSM (60s cache).
   - Missing or invalid header → `403 Forbidden` with `{"ok": false}`, no side effects.
   - Failure to read the secret from SSM → exception caught, logged (type + status) and
     `200 OK` with no side effects.
2. **Dynamic allowlist by `from.id` and partner routing** — never hardcode IDs. The list
   is read from `/harpy-bot/allowed-users` (JSON) with a **60-second** in-memory cache.
   - `from.id` (integer) not in the JSON → silently ignore and return `200 OK`, except
     for the configured partner private chat below.
   - `chat.type` `group` or `supergroup` whose `chat.id` is mapped in the optional
     `/harpy-bot/group-profiles` parameter (e.g., a private forum mapped to `admin`) →
     the mapped profile, but only for senders whose own allowlist profile equals it
     (a group mapped to `"casa"` serves any allowed sender). Other allowlisted senders
     in a group mapped to a different profile are ignored (no privilege escalation).
   - other `chat.type` `group` or `supergroup` (with `from.id` in the allowlist) →
     profile `casa` (fallback for unmapped groups).
   - `chat.type` `private` whose `chat.id` matches the optional `PARTNER_CHAT_ID`
     environment variable → profile `partner`. Empty/unset disables this routing; it
     never overrides `group`/`supergroup` mapping or `casa` fallback. A non-integer value
     is ignored and logged as `invalid_partner_chat_id_config` without the raw value.
   - other `chat.type` `private` → profile equals the value mapped to the ID in the JSON
     (e.g., `admin`, `guest`, `partner`). A `"casa"` value in the JSON is also allowed.
3. **Message filter** — process only updates containing `message.text` (a string).
   Photos, stickers, documents, captions, `edited_message`, `callback_query`,
   `channel_post`, etc. → immediate `200 OK`, no side effects. Malformed messages (missing
   integer `from.id`, `chat.id`, `chat.type` or `message_id`, or a `message_thread_id`
   that is not a positive integer when present) are also ignored with `200 OK`. Forum
   topics are regular `message` updates in a `supergroup`; `message.message_thread_id`
   is passed through in the SQS payload and the power-on notice is sent in the same
   topic. Replies are supported through the optional `reply_to` payload field (see
   below), including replies with photo/document captions.
4. **Log privacy** — never log message text, `chat_id`, user IDs, tokens or secrets. On
   errors, log only `action`, exception type and `status_code` (HTTP or Tuya business
   code). Do not log `str(exc)` or tracebacks.
5. **Tuya Cloud API (`tuya_client.py`)** — Western America region
   (`https://openapi.tuyaus.com`, configurable via `TUYA_BASE_URL`).
   - Official HMAC-SHA256 signature:
     `stringToSign = METHOD + "\n" + sha256(body) + "\n\n" + path(+sorted query)`;
     `sign = HMAC-SHA256(client_id + access_token + t + stringToSign, secret)` as
     uppercase hex. Token at `GET /v1.0/token?grant_type=1` (in-memory cache; refreshed
     60s before expiry and on `code == 1010`).
   - Status: `GET /v1.0/devices/{device_id}/status` → look for `switch_1`.
   - If `switch_1 == false`: `POST /v1.0/devices/{device_id}/commands` with
     `{"commands": [{"code": "switch_1", "value": true}]}` and send a Telegram message
     saying the PC is powering on (~30s). If `switch_1 == true`: **no** notice.
6. **Enqueueing** — always send the versioned payload below to SQS (even if Tuya or the
   Telegram notice fails).
7. **Stop commands (`/stop`, `/cancel`, `/stop all`)** — handled in the Lambda before the
   normal enqueue when `SQS_CONTROL_QUEUE_URL` is configured:
   - `/stop` and `/cancel` (optional `@bot` mention, case-insensitive) target the current
     chat/topic (`scope: "topic"`); `/stop all` / `/cancel all` targets every active turn
     (`scope: "all"`) and is accepted only for the `admin` profile (other profiles get a
     rejection reply and no enqueue).
   - Only `message.text` is parsed (captions/photos stay normal messages); unknown arguments
     get a usage reply. The allowlist/profile rules above still apply first.
   - The PC power-on path (`_ensure_pc_awake`) is skipped; Tuya is read with
     `get_switch_state()`. If `switch_1` is off, the Lambda replies “Nothing is running right
     now.” and does not enqueue. A Tuya read failure is logged (type + status) and the stop
     is still enqueued.
   - The stop control payload is sent to `harpy-bot-control-queue` and the Lambda sends a
     best-effort acknowledgement in the same chat/topic (“Stop requested - I will interrupt
     the running task.” or the `all` variant). SQS send failure returns a failure reply; the
     response to Telegram is still `200 OK`. When `SQS_CONTROL_QUEUE_URL` is empty, stop
     commands fall back to the legacy normal enqueue.
8. **Error behaviour** — every exception (SSM, Tuya, Telegram, SQS, env vars) is caught and
   logged with type + status code; the Lambda **always returns `200 OK`** to Telegram,
   except for an invalid/missing secret (`403 Forbidden`). Non-POST requests (e.g., health
   checks) return `200 OK` with no side effects.

### SQS payload (versioned)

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
  "raw_update": {},
  "reply_to": {
    "message_id": 321,
    "from_is_bot": true,
    "source": "quote | text | caption | media",
    "text": "...",
    "media": "[documento: harpy-admin-20261221-120000.md]"
  }
}
```

| Field | Description |
|---|---|
| `v` | Payload schema version (currently `1`, constant `PAYLOAD_VERSION`). |
| `profile` | Resolved profile (mapped group profile for a chat in `/harpy-bot/group-profiles`; `casa` for other group/supergroup chats; `partner` for the configured partner private chat; JSON value for other private chats). |
| `chat_id` | `message.chat.id` (agent reply destination). |
| `chat_type` | `message.chat.type` (`private`, `group`, `supergroup`). |
| `from_id` | `message.from.id` (sender validated against the allowlist). |
| `message_id` | `message.message_id`. |
| `message_thread_id` | Optional `message.message_thread_id` (positive integer) for forum topic messages; `null` for private chats, regular groups and the forum General topic. |
| `text` | `message.text` (or `message.caption` for photos/image documents). |
| `raw_update` | Complete Telegram update object. |
| `attachments` | Optional list of inbound photo/image-document metadata. |
| `reply_to` | Optional one-level reply context (omitted when absent/ignored). `message_id`, `from_is_bot` (from `from.is_bot`, `false` when `from` is absent), `source` (`quote`, `text`, `caption`, or `media` for media without text), `text` (selected `message.quote.text` first, then replied `text`/`caption`, capped at 800 chars with `…`), and optional `media` indicator (`[foto]`, `[documento: name.md]`, `[áudio: name]`, `[voz]`, …). Never follows nested `reply_to_message`; ignores `external_reply`, `forum_topic_created` and contentless service/anchor messages. |

### Control queue payload (`v = 1`, `harpy-bot-control-queue`)

```json
{
  "v": 1,
  "command": "stop",
  "scope": "topic",
  "profile": "admin",
  "chat_id": -100123,
  "chat_type": "supergroup",
  "from_id": 456,
  "message_id": 790,
  "message_thread_id": 42,
  "requested_at": 1760000000
}
```

`scope` is `"topic"` (match `chat_id` + `message_thread_id`) or `"all"` (admin-only global
stop). The local agent's control listener validates every field, ignores stale commands
(`requested_at` older than `CONTROL_STOP_MAX_AGE_SECONDS`), replies when nothing is running
or a stop is already in progress, and confirms a stopped turn in the topic.

## Dynamic allowlist in SSM

- **Parameter:** `/harpy-bot/allowed-users` (`String`, `Standard` tier).
- **Format:** JSON object `{"<from.id>": "<profile>"}`, with numeric keys as strings and
  non-empty string values. Example:

```json
{
  "12345678": "admin",
  "87654321": "guest",
  "23456789": "partner"
}
```

- **Profiles:** in private chats the profile is the JSON value, except the configured
  partner private chat (`PARTNER_CHAT_ID`) which resolves to `partner`; in
  `group`/`supergroup` the profile is `casa`, unless the chat is mapped in
  `/harpy-bot/group-profiles`.
- **Invalid JSON** (non-object, empty/non-string value) → exception caught, logged by type,
  update ignored with `200 OK`.
- **Cache:** 60s in the Lambda memory; SSM updates propagate within 60s, with no deploy or
  `terraform apply` (the parameter has `lifecycle { ignore_changes = [value] }`).

### Supergroup routing map in SSM

- **Parameter:** `/harpy-bot/group-profiles` (`String`, `Standard` tier, optional; default
  `{}`). Format: JSON object `{"<chat_id>": "<profile>"}` with integer chat ids as string
  keys and profile values restricted to `admin`, `guest`, `casa` or `partner`.
- **Precedence:** a mapped `group`/`supergroup` chat routes to the mapped profile when the
  sender's allowlist profile equals it (a group mapped to `"casa"` serves any allowed
  sender); other allowlisted senders in that chat are ignored. Unmapped groups keep the
  `casa` fallback. Example: a private forum mapped to `admin` is served only by senders
  whose `/harpy-bot/allowed-users` value is `admin`.
- **Validation:** invalid JSON, non-integer chat-id keys or unknown profile values raise
  and the update is ignored with `200 OK` (fail closed; logs carry only exception type).
- **Cache:** 60s in the Lambda memory, same TTL as the allowlist; the parameter is only
  read for `group`/`supergroup` messages.

Update users:

```bash
aws ssm put-parameter \
  --name /harpy-bot/allowed-users \
  --type String \
  --value '{"12345678":"admin","87654321":"guest"}' \
  --overwrite \
  --region sa-east-1
```

Route a private forum supergroup to the admin profile (never commit real chat IDs):

```bash
aws ssm put-parameter \
  --name /harpy-bot/group-profiles \
  --type String \
  --value '{"-1001234567890":"admin"}' \
  --overwrite \
  --region sa-east-1
```

Check the current values:

```bash
aws ssm get-parameter \
  --name /harpy-bot/allowed-users \
  --query 'Parameter.Value' \
  --output text \
  --region sa-east-1

aws ssm get-parameter \
  --name /harpy-bot/group-profiles \
  --query 'Parameter.Value' \
  --output text \
  --region sa-east-1
```

## SSM, environment variables and IAM

| Resource | Location | Content |
|---|---|---|
| `/harpy-bot/allowed-users` | SSM `String` Standard | Allowlist JSON (updated outside Terraform). |
| `/harpy-bot/group-profiles` | SSM `String` Standard | Optional supergroup routing JSON `{"<chat_id>": "<profile>"}` (updated outside Terraform; default `{}`). |
| `/harpy-bot/telegram-webhook-secret` | SSM `SecureString` Standard | `setWebhook` `secret_token`; validated in the header. |
| `TELEGRAM_BOT_TOKEN` | Lambda env var (sensitive) | BotFather token. |
| `TUYA_CLIENT_ID`, `TUYA_CLIENT_SECRET`, `TUYA_DEVICE_ID` | Lambda env var | Tuya project credentials (`CLIENT_SECRET` sensitive). |
| `TUYA_BASE_URL` | Lambda env var (via Terraform var) | `https://openapi.tuyaus.com` (Western America). |
| `PARTNER_CHAT_ID` | Lambda env var (via Terraform var) | Optional Telegram chat_id of the partner private chat routed to profile `partner`; empty disables. |
| `SQS_CONTROL_QUEUE_URL` | Lambda env var (output `sqs_control_queue_url` in the worker `.env`) | Out-of-band control queue URL; empty disables stop-command routing. |
| `ALLOWED_USERS_PARAM`, `GROUP_PROFILES_PARAM`, `WEBHOOK_SECRET_PARAM`, `SQS_QUEUE_URL`, `TELEGRAM_API_BASE`, `LOG_LEVEL` | Lambda env var | Set by Terraform. |

**Lambda IAM (least privilege):**

- `ssm:GetParameter` only on `/harpy-bot/allowed-users`, `/harpy-bot/group-profiles` and
  `/harpy-bot/telegram-webhook-secret`;
- `sqs:SendMessage` only on the `harpy-bot-queue` and `harpy-bot-control-queue` queues;
- `logs:CreateLogStream` and `logs:PutLogEvents` only on the Lambda's own log group.

No `ssm:*`, `ssm:GetParametersByPath`, `sqs:*`, `kms:*` or broad managed policies.

## Terraform (`infra/`)

- AWS provider `~> 6.0`, `archive` provider `~> 2.4`, Terraform `>= 1.9.0`.
- Local state (no remote backend to keep cost at zero). `*.tfstate*` and `*.tfvars` are
  in `.gitignore` — **never commit** them. `infra/terraform.tfvars.example` documents the
  expected local variables with placeholders.
- Variables defined in `variables.tf`: `aws_region` (default `sa-east-1`),
  `project_name` (default `harpy-bot`), `telegram_bot_token`, `telegram_webhook_secret`,
  `tuya_base_url` (default `https://openapi.tuyaus.com`), `tuya_client_id`,
  `tuya_client_secret`, `tuya_device_id`, `allowed_users_json`, `partner_chat_id`
  (default `""`; optional partner private chat routed to profile `partner`),
  `group_profiles_json` (default `"{}"`; optional group/supergroup `chat_id` → profile map),
  `log_retention_days` (default 7, max 7).
- Outputs in `outputs.tf`: `lambda_function_url` (required), `lambda_function_name`,
  `sqs_queue_url`, `sqs_queue_arn`, `sqs_control_queue_url`, `sqs_control_queue_arn`,
  `allowed_users_parameter_name`, `webhook_secret_parameter_name`, `aws_region`.

Commands:

```bash
terraform -chdir=infra fmt -recursive
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra init
terraform -chdir=infra validate
terraform -chdir=infra plan
terraform -chdir=infra apply
terraform -chdir=infra output -raw lambda_function_url
```

For local `plan`/`apply`, export sensitive variables via `TF_VAR_*` (or a local,
unversioned `terraform.tfvars`):

```bash
export TF_VAR_telegram_bot_token=...
export TF_VAR_telegram_webhook_secret=...
export TF_VAR_tuya_client_id=...
export TF_VAR_tuya_client_secret=...
export TF_VAR_tuya_device_id=...
export TF_VAR_allowed_users_json='{"12345678":"admin"}'
export TF_VAR_partner_chat_id=...   # optional; empty disables partner routing
export TF_VAR_group_profiles_json='{"-1001234567890":"admin"}'  # optional; default "{}"
```

### Local AWS provisioning

For local AWS provisioning (production deploy from this machine with local Terraform state),
read and execute `.claude/skills/provision-aws/SKILL.md` directly when asked.

## Tests (`pytest`)

- Tests in `src/webhook/tests/` (`test_handler.py`, `test_users_store.py`,
  `test_tuya_client.py`); fakes and builders in `src/webhook/tests/helpers.py`.
- The tests do not access the network, AWS or Telegram: they use fakes injected through
  `handler.set_dependencies(...)`, `FakeSsmClient`, `FakeSqsClient`, `FakeTuya` and
  `FakeUrlOpen`.
- Coverage: secret validation (403/200), case-insensitive header, HTTP method,
  JSON/base64 body, `message.text` filter, allowlist/profiles (including partner routing
  and `casa` group precedence), supergroup routing map (`/harpy-bot/group-profiles`:
  mapped profile only for matching senders, `casa` fallback, invalid config fail-closed,
  60s cache), `message_thread_id` pass-through and validation (forum topics, power-on
  notice in the same topic), 60s TTL cache, Tuya HMAC-SHA256 signature
  (token/status/commands), token cache/refresh/1010, `switch_1` on/off, Telegram notice
  only when off, versioned SQS payload, SSM/Tuya/Telegram/SQS failures always returning
  200, logs free of text/tokens/secrets, and env var wiring. Stop commands cover `/stop`,
  `/cancel`, `@bot` mentions, `/stop all` admin restriction, topic payloads/acks,
  read-only Tuya PC-off replies, Tuya read failures, invalid arguments, control queue
  send/ack failures, caption/regular-text filtering, legacy fallback without
  `SQS_CONTROL_QUEUE_URL`, and `SQS_CONTROL_QUEUE_URL` env wiring. Reply context
  covers topic anchors/service messages (ignored), user/bot text replies, `quote.text`
  precedence, photo/document/audio/voice indicators (including bot `.md` documents),
  media-only replies (`source: media`), missing `from`, 800-char truncation,
  non-recursion and `external_reply` safety.

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
.venv/Scripts/python -m pytest
# Linux/macOS: .venv/bin/python -m pytest
```

Every new behaviour must come with tests. Do not introduce runtime dependencies beyond
the standard library + `boto3`.

## CI/CD and GitHub configuration

`.github/workflows/terraform.yml` runs on **PRs to `main`**:

1. **Pytest** — Python 3.13, installs `requirements-dev.txt` and runs `python -m pytest`.
2. **Terraform** — `terraform fmt -check -recursive`, `terraform init`,
   `terraform validate` and `terraform plan` in `infra/`, with variables coming from the
   repository Variables/Secrets (`TF_VAR_*`).

### Repository Variables and Secrets (`leomachadop/harpy-iac`)

| Type | Name | Purpose |
|---|---|---|
| Variable | `AWS_REGION` | AWS region (`sa-east-1`) → `TF_VAR_aws_region` and `AWS_REGION`. |
| Variable | `TUYA_BASE_URL` | Tuya endpoint (`https://openapi.tuyaus.com`) → `TF_VAR_tuya_base_url`. |
| Secret | `AWS_ACCESS_KEY_ID` | AWS credential for `terraform plan`. |
| Secret | `AWS_SECRET_ACCESS_KEY` | AWS credential for `terraform plan`. |
| Secret | `TELEGRAM_BOT_TOKEN` | Bot token → `TF_VAR_telegram_bot_token`. |
| Secret | `TELEGRAM_WEBHOOK_SECRET` | Webhook `secret_token` → `TF_VAR_telegram_webhook_secret`. |
| Secret | `TUYA_CLIENT_ID` | Tuya Access ID → `TF_VAR_tuya_client_id`. |
| Secret | `TUYA_CLIENT_SECRET` | Tuya Access Secret → `TF_VAR_tuya_client_secret`. |
| Secret | `TUYA_DEVICE_ID` | Tuya device ID → `TF_VAR_tuya_device_id`. |
| Secret | `ALLOWED_USERS_JSON` | Initial allowlist → `TF_VAR_allowed_users_json`. |
| Secret | `PARTNER_CHAT_ID` | Optional partner private chat_id → `TF_VAR_partner_chat_id` (empty disables). |

```bash
gh variable set AWS_REGION --body "sa-east-1" -R leomachadop/harpy-iac
gh variable set TUYA_BASE_URL --body "https://openapi.tuyaus.com" -R leomachadop/harpy-iac
gh secret set TELEGRAM_BOT_TOKEN -R leomachadop/harpy-iac
```

> While the Secrets hold placeholders, the `Terraform` job fails at the `terraform plan`
> step (invalid AWS credentials); `fmt`, `validate` and `Pytest` still pass.

## Operations — next steps

1. **Fill in the real Secrets** (`gh secret set ...`) and apply the infrastructure
   (`terraform -chdir=infra apply` with AWS credentials from an IAM user allowed to create
   Lambda, Function URL, SQS, SSM, IAM and CloudWatch Logs).
2. **Register the Telegram webhook** using the Function URL:

   ```bash
   FUNCTION_URL=$(terraform -chdir=infra output -raw lambda_function_url)

   curl -sS -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
     -H "Content-Type: application/json" \
     -d "{\"url\":\"${FUNCTION_URL}\",\"secret_token\":\"<TELEGRAM_WEBHOOK_SECRET>\",\"allowed_updates\":[\"message\"]}"

   curl -sS "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getWebhookInfo"
   ```

3. **Update allowed users** via `aws ssm put-parameter --overwrite` (see "Dynamic
   allowlist in SSM"); the Lambda picks it up within 60s.
4. **Validate the flow**: send a message from an allowed user, check the PC powering-on
   notice (~30s) when `switch_1` was off, and inspect the queue:

   ```bash
   aws sqs receive-message \
     --queue-url "$(terraform -chdir=infra output -raw sqs_queue_url)" \
     --wait-time-seconds 10 \
     --max-number-of-messages 1 \
     --region sa-east-1
   ```

5. **Local agent (Windows)**: consume `harpy-bot-queue` with long polling
   (`receive_wait_time_seconds = 20`) and handle the `v=1` payload.

## Conventions

- **Branches/PRs:** create branches from `main` (e.g., `feat/...`, `fix/...`) and open a
  PR to `main`; CI validates the PR.
- **Commits:** Conventional Commits (`feat`, `fix`, `test`, `ci`, `docs`, `chore`).
- **Never hardcode chat IDs:** supergroup routing lives in the dynamic SSM parameters
  (`/harpy-bot/allowed-users`, `/harpy-bot/group-profiles`), never in code or tests.
- **Language:** all repository content (docs, comments, docstrings, log/error messages,
  Terraform descriptions and test data) is written in **English**. The `"casa"` profile
  value is a business identifier from the specification and must remain `"casa"`.
- **Python:** standard library + `boto3` only at runtime; type hints and
  `from __future__ import annotations`; keep functions pure/injectable to ease testing;
  never log sensitive data.
- **Terraform:** always run `terraform fmt -recursive` before committing; keep the lock
  file versioned; resource names prefixed with `var.project_name`; tags via
  `default_tags`; every new resource must respect the zero-cost constraints.
- **Security:** never commit `.venv/`, `build/`, `*.zip`, `*.tfstate*`,
  `*.tfvars`/`*.tfvars.json` or real secrets.
