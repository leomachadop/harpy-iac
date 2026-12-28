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
   │    ├─ /harpy-bot/telegram-webhook-secret  (SecureString) → validates the Telegram header (403 if invalid)
   │    ├─ /harpy-bot/allowed-users            (String, JSON) → dynamic allowlist, 60s cache
   │    ├─ /harpy-bot/group-profiles           (String, JSON) → optional chat_id → profile map, 60s cache
   │    ├─ /harpy-bot/power-api-token          (SecureString) → Bearer auth for /power/* (hmac.compare_digest)
   │    └─ /harpy-bot/power-state              (String, JSON) → active_request_id/status/requested_at/cancelled_at/updated_at
   ├─ Telegram webhook route only: X-Telegram-Bot-Api-Secret-Token (never accepts Bearer)
   ├─ Power routes only: POST /power/schedule-off and /power/cancel-off (Bearer, never accepts Telegram secret)
   ├─ PARTNER_CHAT_ID (optional env var) → partner private chat routed to profile "partner"
   ├─ Tuya Cloud API (Western America, HMAC-SHA256)
   │    ├─ switch_1 == false → turns the PC on + notifies on Telegram (~30s)
   │    ├─ /pcoff reads switch_1 (never turns the PC on) and enqueues pc_off directly
   │    └─ /power/schedule-off schedules the delayed switch_1=false (no immediate change)
   ├─ Telegram Bot API (sendMessage) — power-on notice, /stop, /pcoff and /pccancel replies
   ├─ SQS harpy-bot-queue (Standard) — versioned payload v=1
   ├─ SQS harpy-bot-control-queue (Standard) — action payloads: stop_all / pc_off / pc_cancel
   └─ SQS harpy-bot-power-delay-queue (Standard, per-message DelaySeconds 1..900)
                                        │
                                        ▼
          Lambda harpy-bot-power-consumer (SQS trigger, batch size 1)
            └─ re-reads /harpy-bot/power-state; only when active_request_id matches
               and status == scheduled → Tuya switch_1=false → status completed
                                        │
                      Local agent (Windows) — SQS consumer + control listener + host power_watcher
                                        │
                 Power API base URL = Function URL output `power_api_base_url`
```

### Repository structure

```
README.md                         # overview and quick-start guide
AGENTS.md                         # this document (architecture, conventions and operations)
pytest.ini                        # pytest configuration
requirements-dev.txt              # test-only dependencies (pytest, boto3)
infra/
  main.tf                         # terraform + S3 remote backend + AWS provider + default_tags
  variables.tf                    # input variables (with validations)
  sqs.tf                          # harpy-bot-queue + control queue + power delay queue
  ssm.tf                          # SSM parameters (allowlist, webhook secret, power token/state)
  iam.tf                          # webhook + power consumer roles and least-privilege policies
  lambda.tf                       # webhook Lambda/Function URL + power consumer Lambda/SQS trigger
  outputs.tf                      # Function URL, queue URLs, parameter names, etc.
  .terraform.lock.hcl             # provider lock file (versioned)
  terraform.tfvars.example        # local variables example with placeholders
src/webhook/
  handler.py                      # entrypoint handler.lambda_handler (Telegram + /power/* routes)
  users_store.py                  # SSM parameter TTL cache + dynamic allowlist
  tuya_client.py                  # Tuya client (HMAC-SHA256, token, switch_1 on/off)
  power_store.py                  # /harpy-bot/power-state JSON helpers (SSM)
  power_consumer.py               # delayed switch_1=false consumer Lambda entrypoint
  tests/                          # unit tests (pytest) with fakes, no network/AWS
config/
  telegram_commands.json          # Telegram "/" command menu: "default" list and "admin" list
  telegram_webhook.json           # Telegram webhook subscription: allowed_updates
scripts/
  set_telegram_commands.sh        # wrapper: registers the Telegram command menu (setMyCommands)
  set_telegram_commands.py        # reads admin ids from SSM, calls setMyCommands, verifies with getMyCommands
  set_telegram_webhook.sh         # wrapper: registers the Telegram webhook (setWebhook)
  set_telegram_webhook.py         # reads Terraform outputs and SSM, calls setWebhook, verifies with getWebhookInfo
  tests/                          # unit tests for the deployment scripts
.github/workflows/terraform.yml   # CI/CD: pytest, fmt, validate, plan on PRs; plan + apply on push to main / workflow_dispatch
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
- **No extra paid resources**: no X-Ray, Provisioned Concurrency, WAF or KMS CMK
  (never version `*.tfstate`).
- **Approved exception — S3 remote state bucket:** a single private S3 bucket for the
  Terraform state (`harpy-iac/terraform.tfstate`) is allowed so GitHub Actions can plan
  and apply against the real infrastructure. It must use S3 default encryption
  (SSE-S3, no KMS CMK), versioning, Block Public Access, and native S3 lockfiles
  (`use_lockfile = true`, Terraform >= 1.10) — **no DynamoDB lock table**. The state file
  is a few KB, so storage/request usage stays negligible.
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
3. **Message filter** — process updates containing `message.text` (a string), a
   `message.caption`, photos, image documents or supported document attachments.
   Supported documents: text files (`.md`, `.markdown`, `.txt`, `.csv`, `.json` →
   `category: "text"`) and office files (`.pdf`, `.docx`, `.xlsx`, `.xls`, `.pptx` →
   `category: "office"`). Classification uses the lowercased `file_name` extension
   first (Telegram often sends `.md` as `application/octet-stream`, `text/plain` or
   without `mime_type`); image documents keep the historical rule (`mime_type`
   starting with `image/` → `category: "image"`); only when `file_name` is missing or
   has no extension is `mime_type` used as a fallback (`text/*` or
   `application/json` → `text`; PDF/DOCX/XLSX/XLS/PPTX MIME types → `office`).
   Files larger than 20 MB are still enqueued with their `file_size` so the worker can
   inform the user. The Lambda never downloads files or inspects their bytes.
   Stickers, unsupported documents (`.zip`, `.exe`, `.dmg`, legacy `.doc`, ...)
   without text, `edited_message`,
   `channel_post`, etc. → immediate `200 OK`, no side effects (an unsupported document
   sent with a caption still enqueues the caption, without the file). Malformed messages (missing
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
7. **Global stop command (`/stop`, `/stop all`, `/cancel`, `/cancel all`)** — handled in the
   Lambda before the normal enqueue:
   - `/stop` without arguments and `/stop all` (and the `/cancel` aliases, which share the
     same handler) are now equivalent: they send `action: "stop_all"` with a fresh
     `request_id` (UUID) and `requested_at` (epoch UTC) to `harpy-bot-control-queue`.
   - Only the `admin` profile may trigger it (other profiles get a rejection reply and no
     enqueue); unknown arguments get a usage reply. Only `message.text` is parsed.
   - The Tuya wake check (`_ensure_pc_awake`) **and** any Tuya read are skipped, so `/stop`
     works without touching Tuya. The Lambda sends a best-effort acknowledgement; SQS
     failure returns a failure reply. The Telegram response is still `200 OK`.
8. **Power commands (`/pcoff`, `/pccancel`) — admin only, no Tuya wake:**
   - `/pcoff` reads `switch_1` via `get_switch_state()`. If OFF it replies that the PC is
     already offline and enqueues nothing. If ON it triggers the shutdown flow directly (the
     host watcher's ~30s cancel window aborted by `/pccancel` is the safety net): it
     generates `request_id` (UUID) + `requested_at`, marks any previous pending
     (`requested`/`scheduled`) request as superseded in the state, writes
     `status: "requested"` to `/harpy-bot/power-state` and sends `action: "pc_off"` with
     `ttl_seconds: 60` to `harpy-bot-control-queue`. It never turns the outlet off. SQS
     failure marks the state `cancelled` and replies failure. It replies with a single
     acknowledgement message (`PC_OFF_SCHEDULED_MESSAGE`); the worker must not send a
     duplicate success reply for `pc_off` (it only reports real failures). Only `/pcoff`
     with no arguments is accepted. (Power commands do not use inline buttons. Mission notifications sent by harpy-bot-agent v2.7.0 or later use inline buttons; their clicks arrive as `callback_query` updates, which the webhook subscribes to through `config/telegram_webhook.json`.)
   - `/pccancel` reads `active_request_id` from the state (or generates a control UUID when
     no state is stored), writes `status: "cancelled"` + `cancelled_at` and sends
     `action: "pc_cancel"` with that `request_id` to the control queue. Cancellation is
     enforced server-side: a late `/power/schedule-off` for a cancelled id is rejected and
     the delayed consumer aborts before `switch_1=false`.
   - The `/pcoff` acknowledgement starts with "SHUTTING DOWN the PC" and the
     `/pccancel` confirmation says "PC shutdown CANCELLED. The PC stays on." so the
     two are clearly distinct.
9. **Help command (`/help`, `/ajuda`, `/start`)** — handled in the Lambda for every
   authorized profile, after profile resolution (unauthorized users are still ignored)
   and before the power commands and the Tuya wake check (`_ensure_pc_awake`):
   - Replies directly on Telegram (same topic via `message_thread_id`) with an English
     command list, without enqueueing to SQS, calling the LLM or touching Tuya.
   - The `admin` profile gets `/help`, `/stop` (or `/stop all`), `/pcoff` and
     `/pccancel`; every other profile (`guest`, `casa`, `partner`) gets only `/help`.
   - Only `message.text` is parsed (captions keep the normal enqueue path), with the
     same `@botname`, case and whitespace rules as the other commands. Arguments are
     ignored.
10. **Power API routes (`POST /power/schedule-off`, `POST /power/cancel-off`)** — the
   `power_watcher` on the host uses these routes; no Tuya credentials on the PC and no
   energy-consumption reading:
   - Authentication is fully separated from the Telegram webhook: `/power/*` accepts only
     `Authorization: Bearer <token>` compared in constant time (`hmac.compare_digest`)
     against the SSM SecureString `/harpy-bot/power-api-token`; the Telegram
     `X-Telegram-Bot-Api-Secret-Token` header is never accepted there. The Telegram webhook
     route (`/`) still accepts only the Telegram secret header and never accepts Bearer.
   - `POST /power/schedule-off` body `{"request_id": "<uuid>", "delay_seconds": 180}` (default
     180, integer 1..900): rejects with `409` when the stored state is `cancelled` for that
     request, when `request_id` is in `superseded_request_ids`, when it diverges from
     `active_request_id`, when there is no active request, or when the status is
     `completed`; returns `200` idempotently when already `scheduled` for the same id;
     otherwise sets `status: "scheduled"` and sends a delayed
     `{"v": 1, "action": "switch_off", "request_id": ..., "delay_seconds": ...,
     "scheduled_at": ...}` to the dedicated `harpy-bot-power-delay-queue` with
     `DelaySeconds = delay_seconds`. `400` for invalid JSON/request_id/delay, `500` for
     state/enqueue failures (state reverts to `requested` on enqueue failure), `503` when
     token config is unavailable.
   - `POST /power/cancel-off` body `{"request_id": "<uuid>"}` marks the matching active
     request `cancelled` + `cancelled_at` (`409` on mismatch/completed, `400` invalid body).
   - Delayed consumer (`harpy-bot-power-consumer`, SQS trigger batch size 1): re-reads the
     state right before acting; aborts and logs when `active_request_id != request_id` or
     `status != "scheduled"` (e.g. `cancelled`); otherwise sends Tuya `switch_1 = false`,
     sets `status: "completed"` and logs structured `power_switch_off_completed`. Tuya/state
     errors are logged and re-raised so SQS retries (idempotent `switch_1=false`). No energy
     consumption reading is implemented.
11. **Error behaviour** — every exception (SSM, Tuya, Telegram, SQS, env vars) is caught and
   logged with type + status code; the Telegram route **always returns `200 OK`**, except
   for an invalid/missing secret (`403 Forbidden`). `/power/*` routes return `401`, `400`,
   `404`, `405`, `409`, `500` or `503` as documented above and never return `200` on an
   unhandled failure. Non-POST requests to `/` return `200 OK` with no side effects.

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
| `text` | `message.text` (or `message.caption` for photos and documents). |
| `raw_update` | Complete Telegram update object. |
| `attachments` | Optional list of inbound photo/document metadata (omitted when absent). Photos: `kind: "photo"`, `file_id`, optional `file_unique_id`, `width`, `height`, `file_size`. Documents: `kind: "document"`, `file_id`, optional `mime_type`, `file_unique_id`, `file_name` (sanitized: control characters and `[` `]` replaced by spaces, whitespace collapsed, capped at 200 chars), `file_size`, plus `category` (`image`, `text` or `office`) and `extension` (lowercased, with dot, when the file name has one). `v` stays `1` and `kind` stays `document`, so the contract is backward compatible. |
| `reply_to` | Optional one-level reply context (omitted when absent/ignored). `message_id`, `from_is_bot` (from `from.is_bot`, `false` when `from` is absent), `source` (`quote`, `text`, `caption`, or `media` for media without text), `text` (selected `message.quote.text` first, then replied `text`/`caption`, capped at 800 chars with `…`), and optional `media` indicator (`[foto]`, `[documento: name.md]`, `[áudio: name]`, `[voz]`, …). Never follows nested `reply_to_message`; ignores `external_reply`, `forum_topic_created` and contentless service/anchor messages. |

### Inline button callbacks

Authorized `callback_query` updates are forwarded to the same SQS queue as `v: 1`
payloads. The Lambda authorizes `callback_query.from.id` (the user who clicked), not
the sender of the original message, and resolves the profile from
`callback_query.message.chat` using the same rules as for messages. It preserves the
forum topic in `message_thread_id` and wakes the PC in the same way. The payload has
empty `text`, the original `raw_update`, and:

```json
"callback_query": {
  "id": "<callback query id>",
  "data": "<button data>",
  "message_id": 789
}
```

Malformed callbacks, callbacks without an associated message (such as inline-mode
callbacks), unsupported chat types and unauthorized clicks are ignored without
waking the PC or enqueueing anything. The worker (harpy-bot-agent v2.7.0 or later)
performs the remaining mission, topic and owner authorization checks.

### Control queue payload (`v = 1`, `harpy-bot-control-queue`)

Exact payloads produced by the webhook Lambda (shared contract with `harpy-bot-agent`):

```json
{
  "v": 1,
  "action": "stop_all",
  "request_id": "<uuid>",
  "requested_at": 1760000000,
  "profile": "admin",
  "chat_id": -100123,
  "chat_type": "supergroup",
  "from_id": 456,
  "message_id": 790,
  "message_thread_id": 42
}
```

```json
{
  "v": 1,
  "action": "pc_off",
  "request_id": "<uuid>",
  "requested_at": 1760000000,
  "ttl_seconds": 60,
  "profile": "admin",
  "chat_id": 123,
  "chat_type": "private",
  "from_id": 456,
  "message_id": 790,
  "message_thread_id": null
}
```

```json
{
  "v": 1,
  "action": "pc_cancel",
  "request_id": "<uuid>",
  "requested_at": 1760000000,
  "profile": "admin",
  "chat_id": 123,
  "chat_type": "private",
  "from_id": 456,
  "message_id": 790,
  "message_thread_id": null
}
```

Rules: only the `admin` profile triggers `stop_all`, `pc_off` or `pc_cancel` (validated
both here and in the worker); unknown actions are logged and ignored by the worker. The
same `request_id` (UUID) is created at `/pcoff` and follows
the whole flow: `pc_off` → `shutdown-request.json` → `/power/schedule-off` →
`/power/cancel-off` → `pc_cancel` / `cancel-request.json`. The Lambda sends the immediate
reply for `/pcoff` and `/pccancel`; the worker uses the chat fields only for
real failures (missing/unwritable power dir, write failure) and never calls an LLM for
these actions.

### Delayed power-cut queue (`v = 1`, `harpy-bot-power-delay-queue`)

```json
{
  "v": 1,
  "action": "switch_off",
  "request_id": "<uuid>",
  "delay_seconds": 180,
  "scheduled_at": 1760000180
}
```

Sent by `POST /power/schedule-off` with SQS `DelaySeconds = delay_seconds` (1..900).
Only the consumer Lambda reads this queue; it is never `harpy-bot-control-queue`.

### Power state (`/harpy-bot/power-state`, SSM String JSON)

```json
{
  "active_request_id": "<uuid>",
  "status": "requested | scheduled | cancelled | completed",
  "requested_at": 1760000000,
  "cancelled_at": null,
  "updated_at": 1760000005
}
```

`requested_at`/`cancelled_at` may be `null`; `updated_at` is epoch seconds.
`superseded_request_ids` (bounded list) is added only when a newer `/pcoff`
replaces a pending `requested`/`scheduled` request. The initial value is `{}`.

### Power API routes (host `power_watcher` → Function URL)

| Route | Auth | Body | Responses |
|---|---|---|---|
| `POST /power/schedule-off` | `Authorization: Bearer <HARPY_POWER_API_TOKEN>` | `{"request_id": "<uuid>", "delay_seconds": 180}` (default 180, 1..900) | `200 {ok:true,status:"scheduled",...}` (or `already_scheduled:true`), `400 invalid_json/invalid_request_id/invalid_delay_seconds`, `409 request_cancelled/request_superseded/request_mismatch/no_active_request/request_completed/invalid_state`, `500 enqueue_failed/state_unavailable`, `503 power_control_unavailable` |
| `POST /power/cancel-off` | same Bearer | `{"request_id": "<uuid>"}` | `200 {ok:true,status:"cancelled",...}`, `400`, `409 request_mismatch/request_completed`, `500`, `503` |

`401 unauthorized` for missing/invalid/malformed Bearer or if the Telegram secret is sent
instead; non-POST returns `405`; unknown `/power/*` path returns `404` after auth.
Standardized host/env names (see `harpy-bot-agent` for the watcher):
`HARPY_POWER_API_URL` (use `terraform -chdir=infra output -raw power_api_base_url`),
`HARPY_POWER_API_TOKEN` (same value as `/harpy-bot/power-api-token`),
`HARPY_POWER_DIR` (default `/run/harpy-power` inside the worker container),
`HARPY_COMPOSE_DIR` / `HARPY_COMPOSE_FILE`, `HARPY_POWER_ON_API_ERROR`
(`continue` default or `abort`) and `DRY_RUN=1`.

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

Example allowlist update including the `partner` profile (no `terraform apply` needed;
the Lambda picks it up within 60s):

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

## SSM, environment variables and IAM

| Resource | Location | Content |
|---|---|---|
| `/harpy-bot/allowed-users` | SSM `String` Standard | Allowlist JSON (updated outside Terraform). |
| `/harpy-bot/group-profiles` | SSM `String` Standard | Optional supergroup routing JSON `{"<chat_id>": "<profile>"}` (updated outside Terraform; default `{}`). |
| `/harpy-bot/telegram-webhook-secret` | SSM `SecureString` Standard | `setWebhook` `secret_token`; validated in the header. |
| `/harpy-bot/power-api-token` | SSM `SecureString` Standard | Bearer token for `POST /power/schedule-off` and `POST /power/cancel-off` (constant-time `hmac.compare_digest`); never committed; `ignore_changes` on value. Rotate it in SSM (`ignore_changes`) and update `HARPY_POWER_API_TOKEN` on the host. |
| `/harpy-bot/power-state` | SSM `String` Standard JSON | Power control state `{active_request_id, status, requested_at, cancelled_at, updated_at}` (`status`: `requested \| scheduled \| cancelled \| completed`); `ignore_changes`. |
| `TELEGRAM_BOT_TOKEN` | Lambda env var (sensitive) | BotFather token. |
| `TUYA_CLIENT_ID`, `TUYA_CLIENT_SECRET`, `TUYA_DEVICE_ID` | Lambda env var | Tuya project credentials (`CLIENT_SECRET` sensitive). |
| `TUYA_BASE_URL` | Lambda env var (via Terraform var) | `https://openapi.tuyaus.com` (Western America). |
| `PARTNER_CHAT_ID` | Lambda env var (via Terraform var) | Optional Telegram chat_id of the partner private chat routed to profile `partner`; empty disables. |
| `SQS_CONTROL_QUEUE_URL` | Lambda env var (output `sqs_control_queue_url` in the worker `.env`) | Out-of-band control queue URL for `stop_all` / `pc_off` / `pc_cancel`. |
| `SQS_POWER_DELAY_QUEUE_URL` | Lambda env var (Terraform) | Dedicated delayed queue (`harpy-bot-power-delay-queue`). |
| `POWER_STATE_PARAM`, `POWER_API_TOKEN_PARAM` | Lambda env var (Terraform) | SSM parameter names for the power state and Bearer token. |
| `ALLOWED_USERS_PARAM`, `GROUP_PROFILES_PARAM`, `WEBHOOK_SECRET_PARAM`, `SQS_QUEUE_URL`, `TELEGRAM_API_BASE`, `LOG_LEVEL` | Lambda env var | Set by Terraform. |

**Lambda IAM (least privilege):**

- Webhook role: `ssm:GetParameter` only on `/harpy-bot/allowed-users`,
  `/harpy-bot/group-profiles`, `/harpy-bot/telegram-webhook-secret`,
  `/harpy-bot/power-api-token` and `/harpy-bot/power-state`; `ssm:PutParameter` only on
  `/harpy-bot/power-state`; `sqs:SendMessage` only on `harpy-bot-queue`,
  `harpy-bot-control-queue` and `harpy-bot-power-delay-queue`; logs only on its own log group.
- Power consumer role (`harpy-bot-power-consumer-role`): `ssm:GetParameter` +
  `ssm:PutParameter` only on `/harpy-bot/power-state`; `sqs:ReceiveMessage`,
  `sqs:DeleteMessage`, `sqs:GetQueueAttributes`, `sqs:ChangeMessageVisibility` only on
  `harpy-bot-power-delay-queue`; logs only on its own log group (`7` days).

No `ssm:*`, `ssm:GetParametersByPath`, `sqs:*`, `kms:*` or broad managed policies.

## Terraform (`infra/`)

- AWS provider `~> 6.0`, `archive` provider `~> 2.4`, Terraform `>= 1.10.0` (native S3 lockfiles).
- Remote state in S3 (approved exception above): partial `backend "s3"` in `main.tf` with
  `key = "harpy-iac/terraform.tfstate"`, `encrypt = true`, `use_lockfile = true`; `bucket`
  and `region` are passed at `init` via `-backend-config="bucket=<TF_STATE_BUCKET>"` and
  `-backend-config="region=<AWS_REGION>"`. `*.tfstate*` and `*.tfvars` are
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
  `allowed_users_parameter_name`, `webhook_secret_parameter_name`, `aws_region`,
  `power_api_base_url` (host `HARPY_POWER_API_URL`), `power_api_token_parameter_name`,
  `power_state_parameter_name`, `sqs_power_delay_queue_url`, `sqs_power_delay_queue_arn`,
  `power_consumer_function_name`.
- Extra variable: `power_api_token` (sensitive, >= 16 chars) initializes
  `/harpy-bot/power-api-token`; set it with a strong random value (e.g.
  `openssl rand -hex 32`) via `TF_VAR_power_api_token` / GitHub secret
  `POWER_API_TOKEN` and use the same value in the host watcher as
  `HARPY_POWER_API_TOKEN`. Never commit it or write it in logs.

Commands:

```bash
terraform -chdir=infra fmt -recursive
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra init -backend-config="bucket=<TF_STATE_BUCKET>" -backend-config="region=sa-east-1"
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
export TF_VAR_partner_chat_id=...   # optional; partner private chat routed to profile "partner"; empty disables partner routing
export TF_VAR_group_profiles_json='{"-1001234567890":"admin"}'  # optional; default "{}"
export TF_VAR_power_api_token="<random-power-api-token-24+-chars>"  # openssl rand -hex 32
# Optional (defaults): TF_VAR_aws_region=sa-east-1, TF_VAR_tuya_base_url=https://openapi.tuyaus.com
```

### Local AWS provisioning

Production deploys run automatically in GitHub Actions when changes land on `main`
(see "CI/CD and GitHub configuration"). For local AWS provisioning (break-glass deploy from
this machine, after configuring the S3 backend locally), read and execute
`.claude/skills/provision-aws/SKILL.md` directly when asked.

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
  200, logs free of text/tokens/secrets, and env var wiring. Stop/power commands cover
  `/stop` → `stop_all`, `/stop all` and `/cancel` aliases, admin-only rejection (no Tuya
  calls), invalid arguments, control queue send/ack failures, caption/regular-text
  filtering, missing `SQS_CONTROL_QUEUE_URL`; `/pcoff` switch ON/OFF/Tuya failure,
  direct enqueue with a single Telegram reply, invalid arguments (any argument is
  rejected with the usage reply), UUID/state/superseded/rollback, `/pccancel` with
  and without stored state and idempotency. Power routes cover Bearer auth separation
  (missing/invalid/crossed Telegram secret/Bearer, case-insensitive header, SSM failure,
  empty token), `/power/schedule-off` default/custom/invalid delay, cancelled/superseded/
  mismatch/completed/no-active/idempotent states, delayed SQS payload, enqueue/state
  failures and late `schedule-off` after `/pccancel`; `/power/cancel-off` transitions and
  rejections; the delayed consumer covers `switch_1=false` completion, aborts for
  cancelled/mismatch/not-scheduled, invalid/unknown payloads, Tuya/state failures and
  env wiring; `power_store` covers SSM missing/invalid JSON, serialization and UUID
  canonicalization. Reply context
  covers topic anchors/service messages (ignored), user/bot text replies, `quote.text`
  precedence, photo/document/audio/voice indicators (including bot `.md` documents),
  media-only replies (`source: media`), missing `from`, 800-char truncation,
  non-recursion and `external_reply` safety. Document attachments (`src/webhook/tests/test_document_attachments.py`) cover `.md`/`.markdown` with every common `mime_type` (including missing), `.txt`/`.csv`/`.json`, office formats with and without caption, uppercase extensions, MIME fallback for extensionless names, files over 20 MB, `file_name` sanitization and length cap, rejected types (`.zip`, `.exe`, `.doc`), malformed documents, topics, replies, logging privacy and photo/text regressions.

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
.venv/Scripts/python -m pytest
# Linux/macOS: .venv/bin/python -m pytest
```

Every new behaviour must come with tests. Do not introduce runtime dependencies beyond
the standard library + `boto3`.

## CI/CD and GitHub configuration

`.github/workflows/terraform.yml` runs on **PRs to `main`**, **pushes to `main`** and
**`workflow_dispatch`**. All runs share `concurrency: terraform-aws` with
`cancel-in-progress: false`, so runs are serialized and an in-progress apply is never
cancelled. The `Terraform` job waits for `Pytest` (`needs: pytest`).

1. **Pytest** — Python 3.15, installs `requirements-dev.txt` and runs `python -m pytest`.
2. **Terraform** — `terraform fmt -check -recursive`, `terraform init` with the S3 backend
   (`-backend-config` from `TF_STATE_BUCKET` and `AWS_REGION`), `terraform validate`, then:
   - **PR to `main`:** read-only `terraform plan -lock=false` against the real S3 state.
     If `TF_STATE_BUCKET` is not set yet, the job validates with `init -backend=false`
     and skips the plan (warning annotation). **Never applies.**
   - **Push to `main` (merge):** `terraform plan -out=tfplan`, then
     `terraform apply -auto-approve tfplan` (automatic, no manual approval), then a
     post-apply health check: `GET` Function URL → `200` and `POST` without secret → `403`
     (side-effect free, retried up to 5 times), then the Telegram webhook registration
     (`scripts/set_telegram_webhook.sh`, see [Telegram webhook](#telegram-webhook)), then
     the Telegram command menu registration
     (`scripts/set_telegram_commands.sh`, see [Telegram command menu](#telegram-command-menu)).
   - **`workflow_dispatch`:** same as push to `main`; with the optional `plan_only`
     input set to `true`, only the saved plan runs (no apply, no health check).
   - On push/`workflow_dispatch`, a missing `TF_STATE_BUCKET` fails the job with an
     actionable error.

Variables come from the repository Variables/Secrets (`TF_VAR_*`). All actions run on
Node 24: `actions/checkout@v7`, `actions/setup-python@v7`, `hashicorp/setup-terraform@v4`.

`GROUP_PROFILES_JSON` is intentionally **not** mapped: `group_profiles_json` defaults to
`"{}"` and the SSM parameter has `ignore_changes = [value]`; mapping an unset/empty secret
would fail the JSON object validation.

### Repository Variables and Secrets (`leomachadop/harpy-iac`)

| Type | Name | Purpose |
|---|---|---|
| Variable | `AWS_REGION` | AWS region (`sa-east-1`) → `TF_VAR_aws_region`, `AWS_REGION` and the S3 backend `region`. Defaults to `sa-east-1` when unset. |
| Variable | `TUYA_BASE_URL` | Tuya endpoint (`https://openapi.tuyaus.com`) → `TF_VAR_tuya_base_url`. |
| Variable | `TF_STATE_BUCKET` | Name of the private S3 bucket holding the Terraform state → `-backend-config="bucket=..."`. Required for `plan`/`apply`; never commit the bucket name. |
| Secret | `AWS_ACCESS_KEY_ID` | AWS credential for `terraform plan`/`apply` and S3 state access. |
| Secret | `AWS_SECRET_ACCESS_KEY` | AWS credential for `terraform plan`/`apply` and S3 state access. |
| Secret | `TELEGRAM_BOT_TOKEN` | Bot token → `TF_VAR_telegram_bot_token`. |
| Secret | `TELEGRAM_WEBHOOK_SECRET` | Webhook `secret_token` → `TF_VAR_telegram_webhook_secret`. |
| Secret | `TUYA_CLIENT_ID` | Tuya Access ID → `TF_VAR_tuya_client_id`. |
| Secret | `TUYA_CLIENT_SECRET` | Tuya Access Secret → `TF_VAR_tuya_client_secret`. |
| Secret | `TUYA_DEVICE_ID` | Tuya device ID → `TF_VAR_tuya_device_id`. |
| Secret | `ALLOWED_USERS_JSON` | Initial allowlist → `TF_VAR_allowed_users_json`. |
| Secret | `PARTNER_CHAT_ID` | Optional partner private chat_id → `TF_VAR_partner_chat_id` (empty disables). |
| Secret | `POWER_API_TOKEN` | Initial `/harpy-bot/power-api-token` SecureString → `TF_VAR_power_api_token` (same value as `HARPY_POWER_API_TOKEN` on the host). |

```bash
gh variable set AWS_REGION --body "sa-east-1" -R leomachadop/harpy-iac
gh variable set TUYA_BASE_URL --body "https://openapi.tuyaus.com" -R leomachadop/harpy-iac
gh secret set TELEGRAM_BOT_TOKEN -R leomachadop/harpy-iac
```

Equivalent form with `--repo <owner>/<repo>`, including the other secrets set the same way:

```bash
gh variable set AWS_REGION --body "sa-east-1" --repo <owner>/<repo>
gh variable set TUYA_BASE_URL --body "https://openapi.tuyaus.com" --repo <owner>/<repo>
gh secret set TELEGRAM_BOT_TOKEN --repo <owner>/<repo>
gh secret set TELEGRAM_WEBHOOK_SECRET --repo <owner>/<repo>
gh secret set PARTNER_CHAT_ID --repo <owner>/<repo>
```

Never commit real values: `.env`, `*.tfvars` and `*.tfstate*` are in `.gitignore`. Use
[`infra/terraform.tfvars.example`](infra/terraform.tfvars.example) as a local template
with placeholders.

> While the Secrets hold placeholders, the `Terraform` job fails at the `terraform plan`
> step (invalid AWS credentials); `fmt`, `validate` and `Pytest` still pass.
>
> The IAM user behind `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` needs `s3:ListBucket` on
> the state bucket and `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject` on its objects
> (the lockfile `harpy-iac/terraform.tfstate.tflock` is deleted when the lock is released).
>
> Before the first automated apply, every Secret must hold the real production value —
> especially `TELEGRAM_WEBHOOK_SECRET`, which has no `ignore_changes`: a divergent value
> would make Telegram updates fail with `403` until the deployment synchronizes the
> webhook again (see [Telegram webhook](#telegram-webhook)).

## Telegram webhook

[`config/telegram_webhook.json`](config/telegram_webhook.json) declares the webhook
subscription: `"allowed_updates": ["message", "callback_query"]`. Change that file
through a PR to change the subscription; do not change the webhook by hand for normal
deploys.

[`scripts/set_telegram_webhook.sh`](scripts/set_telegram_webhook.sh) runs
[`scripts/set_telegram_webhook.py`](scripts/set_telegram_webhook.py), which:

1. reads the `lambda_function_url`, `lambda_function_name`,
   `webhook_secret_parameter_name` and `aws_region` outputs from the initialized
   Terraform backend in `infra/`;
2. gets the bot token the same way as the command menu: from `TELEGRAM_BOT_TOKEN` when
   set (CI passes the GitHub secret that Terraform writes into the Lambda environment),
   otherwise from the webhook Lambda environment;
3. reads and decrypts the webhook secret from SSM
   (`/<project>/telegram-webhook-secret`, default `/harpy-bot/telegram-webhook-secret`),
   the same SecureString the Lambda uses;
4. calls `setWebhook`, preserving the existing `max_connections` and pending updates;
5. reads the subscription back with `getWebhookInfo` and exits non-zero if `url` or
   `allowed_updates` differ, or if any request fails.

The script calls `setWebhook` on every run so that a rotated secret is also applied;
Telegram does not return the secret in `getWebhookInfo`. The token and webhook secret
are never printed. This post-apply step adds nothing to Terraform state.
`--dry-run` prints the planned subscription without contacting Telegram or reading the
secret; `--verify-only` only compares with `getWebhookInfo`.

The `Terraform` workflow runs it after a successful apply and health check on `main`
(push to `main`, or `workflow_dispatch` without `plan_only`); it never runs on pull
requests. Required permissions for the AWS credentials: read access to the Terraform
state, `ssm:GetParameter` on the webhook secret parameter and `kms:Decrypt` for its
encryption key, plus `lambda:GetFunctionConfiguration` on the webhook Lambda only when
`TELEGRAM_BOT_TOKEN` is not set. Terraform already reads and decrypts this SSM parameter
when managing it, and the deployment IAM user is managed outside this repository, so no
Lambda IAM policy changes are needed.

## Telegram command menu

The "/" menu in Telegram clients only shows commands registered with the Bot API
`setMyCommands` (or BotFather `/setcommands`); the webhook Lambda answering a command does
not register it. The registration is versioned in this repository:

- [`config/telegram_commands.json`](config/telegram_commands.json) holds the lists:
  - `default` (scope `{"type": "default"}`, everyone): `help` - "Show available commands".
  - `admin` (scope `{"type": "chat", "chat_id": <admin>}`, each admin private chat, and scope
    `{"type": "chat_member", "chat_id": <group>, "user_id": <admin>}` for each admin in each
    known group): `help`, `stop`, `pcoff` and `pccancel` with English descriptions.
  - optional `group_chat_ids`: extra group/supergroup chat ids (negative integers) for the
    `chat_member` scopes; default `[]`.
- [`scripts/set_telegram_commands.sh`](scripts/set_telegram_commands.sh) runs
  [`scripts/set_telegram_commands.py`](scripts/set_telegram_commands.py), which:
  1. reads the admin chat ids from the same SSM allowlist the Lambda uses
     (`/<project>/allowed-users`, default `/harpy-bot/allowed-users`; override with
     `ALLOWED_USERS_PARAM`): every user id whose profile is `admin`. In a private chat the
     chat id equals `from.id`;
  2. collects the group chat ids: every key of the SSM supergroup routing map the Lambda
     uses (`/<project>/group-profiles`, default `/harpy-bot/group-profiles`; override with
     `GROUP_PROFILES_PARAM`; a missing parameter means no groups), plus `PARTNER_CHAT_ID`
     when it is negative (a group id; the partner private chat is positive and is skipped),
     read from the environment or else from the webhook Lambda environment, plus the
     optional `group_chat_ids` config list and the optional comma-separated
     `TELEGRAM_COMMAND_GROUP_CHAT_IDS` environment variable;
  3. gets the bot token from `TELEGRAM_BOT_TOKEN` when set (CI passes the GitHub secret that
     Terraform writes into the Lambda environment), otherwise from the `TELEGRAM_BOT_TOKEN`
     environment variable of the webhook Lambda `<project>-webhook`;
  4. calls `setMyCommands` for the default scope, for each admin private chat, and for each
     admin in each group (`chat_member`), so the admin also sees the full list inside groups
     and forum topics, where the private-chat scope does not apply;
  5. reads every scope back with `getMyCommands` and exits non-zero on any mismatch.

The token is never printed. `--dry-run` prints the planned calls without contacting
Telegram; `--verify-only` only compares with `getMyCommands`. The script is idempotent.

```bash
bash scripts/set_telegram_commands.sh
```

The `Terraform` workflow runs it after a successful apply and health check on `main`
(push to `main`, or `workflow_dispatch` without `plan_only`); it never runs on pull
requests. Required permissions for the AWS credentials: `ssm:GetParameter` on the
allowlist and the group-profiles map (and `lambda:GetFunctionConfiguration` on the webhook
Lambda when `TELEGRAM_BOT_TOKEN` or `PARTNER_CHAT_ID` is not set). Other members of a group
keep the default list. Re-run the script after changing the admin users in the allowlist or
the groups in the group-profiles map outside a deploy.

## Operations — next steps

Prerequisites: Terraform >= 1.9, AWS credentials allowed to create Lambda, Function URL,
SQS, SSM, IAM and CloudWatch Logs, a Tuya project (Western America) and a Telegram bot.

1. **Fill in the real Secrets** (`gh secret set ...`) and apply the infrastructure
   (`terraform -chdir=infra apply` with AWS credentials from an IAM user allowed to create
   Lambda, Function URL, SQS, SSM, IAM and CloudWatch Logs).
2. **Register the Telegram webhook**. The `Terraform` workflow does this automatically
   after every successful apply and health check on `main`, using
   [`config/telegram_webhook.json`](config/telegram_webhook.json) (see
   [Telegram webhook](#telegram-webhook)). Only for a first local deploy or a break-glass
   local deploy, run the same script after applying:

   ```bash
   bash scripts/set_telegram_webhook.sh
   ```

3. **Update allowed users** via `aws ssm put-parameter --overwrite` (see "Dynamic
   allowlist in SSM"); the Lambda picks it up within 60s.
4. **Validate the flow**: send a message from an allowed user, check the PC powering-on
   notice (~30s) when `switch_1` was off, and inspect the queue (note: `receive-message`
   consumes the message):

   ```bash
   aws sqs receive-message \
     --queue-url "$(terraform -chdir=infra output -raw sqs_queue_url)" \
     --wait-time-seconds 10 \
     --max-number-of-messages 1 \
     --region sa-east-1
   ```

5. **Local agent (Windows)**: implement the agent that consumes `harpy-bot-queue` with
   long polling (`receive_wait_time_seconds = 20`) and handles the `v=1` payload.
6. **Real flow test**: test the real Telegram message flow (including the PC-off path →
   power on + notice).

### Power control post-deploy checklist (production order)

1. Merge/deploy `harpy-bot-agent` and configure the host `power_watcher` with
   `DRY_RUN=1`, `HARPY_POWER_API_URL` (output `power_api_base_url`),
   `HARPY_POWER_API_TOKEN` (same value as `/harpy-bot/power-api-token`),
   `HARPY_POWER_DIR`, `HARPY_COMPOSE_DIR` / `HARPY_COMPOSE_FILE`.
2. Configure the `/harpy-bot/power-api-token` secret (GitHub secret `POWER_API_TOKEN` /
   `TF_VAR_power_api_token`), then let the merge to `main` apply automatically (or run
   `terraform -chdir=infra apply` locally) to create `/harpy-bot/power-api-token`
   (SecureString), `/harpy-bot/power-state`, `harpy-bot-power-delay-queue`, the webhook
   env/IAM updates and `harpy-bot-power-consumer`.
3. Verify `POST /power/schedule-off` and `POST /power/cancel-off` reject missing/invalid
   Bearer (`401`) and accept the configured token; run `/pcoff`, `/pccancel` and
   the full flow with `DRY_RUN=1` (no real Tuya cut, no OS shutdown).
4. Only after the dry-run cycle passes, remove `DRY_RUN=1` for the first real shutdown.
   Verify the Token is never printed by the watcher or Lambda logs, and that
   `GET /power-api-token` requires decryption.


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
