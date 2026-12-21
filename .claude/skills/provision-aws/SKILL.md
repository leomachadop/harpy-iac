---
name: provision-aws
description: Local AWS provisioning runbook for harpy-iac (production deploy from the local machine using local Terraform state). Use when the user asks to provision the IaC, deploy to AWS, or publish a new webhook Lambda version — e.g. "provisiona o IaC", "deploy na AWS", "publica a Lambda", "provisionamento local na AWS".
---

# Local AWS provisioning (production deploy)

Local-only runbook for `harpy-iac`: local Terraform state (`infra/terraform.tfstate`) and
deploy executed from the local machine. Follow the steps below in order without
re-discussing the method; stop only on a failure or on a destructive/unexpected change in
the `plan`.

## Rules

- **Strictly local:** local state and deploy from this machine. Do not propose a remote
  backend (S3/HCP), GitHub Actions, or PR validation/review when the request is just to
  provision.
- **Direct execution:** run the steps in order. Do not ask for confirmation of the standard
  flow; stop only on failure or if `terraform plan` shows a destructive or unexpected
  change.
- **Security:** never print, echo, log, commit, or include in summaries any secret, token,
  credential, `.env` value, Terraform state value, or `-var-file` content. Never send real
  Telegram messages during the health probes.
- **Cleanup:** temporary files (`-var-file` and saved plan) live in the OS temp directory
  (outside the repo). Remove all of them at the end, even on error (register a `trap` /
  `finally` cleanup before creating them).

## Exact paths and names

- Repo root: `harpy-iac`; Terraform root: `infra/` — run `terraform -chdir=infra ...` from
  the repo root.
- State: local `infra/terraform.tfstate` (never versioned; `*.tfstate*` and `*.tfvars` are
  gitignored).
- Lambda source: `src/webhook/` (entrypoint `handler.lambda_handler`); the `archive_file`
  data source builds `build/harpy-bot-webhook.zip` during plan/apply.
- Lambda: `harpy-bot-webhook`, runtime `python3.13`, handler `handler.lambda_handler`.
- Outputs: `lambda_function_url`, `lambda_function_name`, `aws_region`.
- AWS credentials: `harpy-bot/.env` on this machine is
  `C:/Users/leomachadop/harpy-bot/.env` (IAM user `harpy-bot`); keys `AWS_REGION`,
  `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`. The sibling `harpy-project/.env` has the
  same AWS keys as fallback. Already-exported environment variables take precedence.
- Python: `.venv/Scripts/python` on Windows (`.venv/bin/python` on Linux/macOS).
- Terraform resolves relative `-var-file`/`-out` paths against the `-chdir` directory, so
  always pass absolute paths for temporary files.

## Step 1 — Pre-checks

1. Confirm `main` is up to date and the working tree is clean:
   ```bash
   git fetch origin main
   git status -sb          # expect "## main...origin/main" with no local changes
   git rev-parse HEAD origin/main   # hashes must match
   ```
   If not on `main`, behind, or dirty: stop and report. Do not reset, stash, or discard
   the user's work.
2. Run the unit tests (all must pass):
   ```bash
   .venv/Scripts/python -m pytest -q    # Windows; .venv/bin/python on Linux/macOS
   ```
3. Run Terraform checks:
   ```bash
   terraform -chdir=infra fmt -check -recursive -no-color
   terraform -chdir=infra init -input=false -no-color
   terraform -chdir=infra validate -no-color
   ```
   Stop on any non-zero exit.

## Step 2 — Credentials and variables

Load the AWS credentials into the process environment for the Terraform/AWS commands,
without printing values. Prefer variables already exported in the environment; otherwise
read only the three `AWS_*` keys from `harpy-bot/.env`. Do not `cat`, `Get-Content`, or
`set -x` on `.env` files. Example (Git Bash):

```bash
set -a
source <(grep -E '^AWS_(REGION|ACCESS_KEY_ID|SECRET_ACCESS_KEY)=' "C:/Users/leomachadop/harpy-bot/.env")
set +a
```

Check which required `TF_VAR_*` variables are already present (print names only, never
values). Required variables (no defaults): `telegram_bot_token`,
`telegram_webhook_secret`, `tuya_client_id`, `tuya_client_secret`, `tuya_device_id`,
`allowed_users_json`. Optional: `partner_chat_id`, `group_profiles_json`, `aws_region`,
`tuya_base_url`.

If any required `TF_VAR_*` is missing, build a temporary JSON var-file silently from the
values already recorded in the local state — never print its contents:

- `infra/terraform.tfstate` → `aws_lambda_function.webhook`
  `instances[0].attributes.environment[0].variables`: `TELEGRAM_BOT_TOKEN`,
  `TUYA_BASE_URL`, `TUYA_CLIENT_ID`, `TUYA_CLIENT_SECRET`, `TUYA_DEVICE_ID`,
  `PARTNER_CHAT_ID`.
- `aws_ssm_parameter.telegram_webhook_secret` → `instances[0].attributes.value`
  → `telegram_webhook_secret`.
- `aws_ssm_parameter.allowed_users` → `instances[0].attributes.value` →
  `allowed_users_json`; `aws_ssm_parameter.group_profiles` →
  `instances[0].attributes.value` → `group_profiles_json`.
- `outputs.aws_region` → `aws_region`; `project_name = "harpy-bot"`.

Example generator (prints only the temp path; run from the repo root):

```bash
VARFILE=$(.venv/Scripts/python -c "
import json, os, tempfile
s = json.load(open('infra/terraform.tfstate', encoding='utf-8'))
res = {f\"{r['type']}.{r['name']}\": r for r in s['resources']}
env = res['aws_lambda_function.webhook']['instances'][0]['attributes']['environment'][0]['variables']
ssm = lambda n: res['aws_ssm_parameter.' + n]['instances'][0]['attributes']['value']
tv = {
    'aws_region': s['outputs']['aws_region']['value'],
    'project_name': 'harpy-bot',
    'telegram_bot_token': env['TELEGRAM_BOT_TOKEN'],
    'telegram_webhook_secret': ssm('telegram_webhook_secret'),
    'tuya_base_url': env['TUYA_BASE_URL'],
    'tuya_client_id': env['TUYA_CLIENT_ID'],
    'tuya_client_secret': env['TUYA_CLIENT_SECRET'],
    'tuya_device_id': env['TUYA_DEVICE_ID'],
    'allowed_users_json': ssm('allowed_users'),
    'partner_chat_id': env['PARTNER_CHAT_ID'],
    'group_profiles_json': ssm('group_profiles'),
}
fd, path = tempfile.mkstemp(prefix='harpy-iac-', suffix='.tfvars.json')
with os.fdopen(fd, 'w', encoding='utf-8') as fh:
    json.dump(tv, fh)
print(path)
")
# NOTE: on Windows the temp path may come back in 8.3 short form; Terraform accepts it.
```

If a required variable cannot be mapped from the state (e.g., a newly added variable),
stop and ask the user for it instead of guessing.

Register cleanup right away, e.g. `trap 'rm -f "$VARFILE" "$PLANFILE"' EXIT` (or try/finally),
so the temp var-file and saved plan are deleted even on failure.

## Step 3 — Plan and apply

1. Generate a saved plan (add `-var-file="$VARFILE"` only when the temp var-file was
   created in Step 2):

   ```bash
   PLANFILE="$(python -c 'import tempfile; print(tempfile.mkstemp(prefix="harpy-iac-", suffix=".tfplan")[1])')"
   terraform -chdir=infra plan -input=false -no-color -lock=false \
     ${VARFILE:+-var-file="$VARFILE"} -out="$PLANFILE"
   ```

2. Inspect the diff before applying:
   - **Safe and expected:** in-place update (`~`) of `aws_lambda_function.webhook` where
     `last_modified` and `source_code_hash` change — this publishes the new Lambda version.
   - **Stop and ask the user for confirmation** if the plan creates (`+`), destroys (`-`),
     or replaces (`-/+`) persistent/critical resources — `aws_ssm_parameter.*`,
     `aws_sqs_queue.*`, `aws_iam_role`/`aws_iam_role_policy`, `aws_lambda_function_url.webhook`,
     `aws_lambda_permission.*`, `aws_cloudwatch_log_group.webhook` — or shows any other
     unexpected change (SSM values, SQS settings, IAM policy, Function URL).
   - Never print sensitive values; Terraform redacts sensitive variables automatically.

3. If the plan is safe and expected, apply exactly the saved plan (no `-var-file` needed):

   ```bash
   terraform -chdir=infra apply -input=false -no-color -auto-approve "$PLANFILE"
   ```

   Expect `Apply complete!` with only the expected resource(s) changed. Delete the saved
   plan immediately after apply (`rm -f "$PLANFILE"`).

4. Delete the temporary var-file as soon as it is no longer needed (after the post-apply
   `plan` in Step 4), and make sure the cleanup trap leaves no temp files behind. If the
   plan was rejected, just delete the temporaries.

## Step 4 — Post-apply health confirmation (no Telegram side effects)

All checks below must pass for the deploy to be considered healthy:

1. **Convergence:** run the post-apply plan (same `-var-file` handling as Step 3):

   ```bash
   terraform -chdir=infra plan -input=false -no-color -lock=false ${VARFILE:+-var-file="$VARFILE"}
   ```

   Must end with `No changes. Your infrastructure matches the configuration.`

2. **Lambda configuration** (via AWS CLI; `aws` is not on PATH on this machine, so the
   boto3 client from `.venv/Scripts/python` is an accepted substitute):

   ```bash
   aws lambda get-function-configuration --function-name harpy-bot-webhook \
     --region sa-east-1 --output json --query \
     '{State:State,LastUpdateStatus:LastUpdateStatus,LastModified:LastModified,Runtime:Runtime,Handler:Handler,CodeSha256:CodeSha256}'
   ```

   Expected: `State: Active`, `LastUpdateStatus: Successful`, `LastModified` updated to the
   deploy time, `Runtime: python3.13`, `Handler: handler.lambda_handler`, and `CodeSha256`
   equal to `source_code_hash` of `aws_lambda_function.webhook` in
   `infra/terraform.tfstate`. Read `source_code_hash` from the state JSON with a script
   that prints only that field — do **not** use `terraform state show` (it would print the
   Lambda environment variables/secrets).

3. **Function URL probes** (side-effect free):

   ```bash
   URL=$(terraform -chdir=infra output -raw lambda_function_url)
   curl -sS "$URL"                                   # GET → 200 {"ok": true}
   curl -sS -X POST "$URL" -H 'Content-Type: application/json' -d '{}'
                                                     # POST without secret → 403 {"ok": false}
   curl -sS -X POST "$URL" -H 'Content-Type: application/json' \
     -H 'X-Telegram-Bot-Api-Secret-Token: invalid-healthcheck-token' -d '{}'
                                                     # POST invalid secret → 403 {"ok": false}
   ```

   Do not send a valid-secret POST or any real Telegram message.

4. **CloudWatch Logs** (group `/aws/lambda/harpy-bot-webhook`, region `sa-east-1`): inspect
   the most recent streams/events and confirm there are no new `ERROR`, exception, or
   traceback entries — only `webhook_secret_rejected` warnings from the invalid probes
   (plus normal `INIT_START`/`START`/`END`/`REPORT` lines).

   ```bash
   aws logs describe-log-streams --log-group-name /aws/lambda/harpy-bot-webhook \
     --order-by LastEventTime --descending --limit 3 --region sa-east-1 \
     --query 'logStreams[*].logStreamName' --output text
   aws logs get-log-events --log-group-name /aws/lambda/harpy-bot-webhook \
     --log-stream-name <stream> --limit 30 --region sa-east-1 \
     --query 'events[*].message' --output text
   ```

5. Confirm completion to the user: steps run, plan summary (`N to add, N to change,
   N to destroy`), resource(s) changed, health results, and the note that probes covered
   only side-effect-free paths (no real Telegram message was sent). Never include secrets,
   tokens, credentials, `.env` values, state values, or var-file contents in the summary.
