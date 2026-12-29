#!/usr/bin/env bash
# Register the HarpyBot Telegram webhook from config/telegram_webhook.json.
# See scripts/set_telegram_webhook.py for details.
# Requires Python 3, boto3, an initialized Terraform backend and AWS credentials.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON:-python3}"

if ! "${PYTHON}" -c "import boto3" >/dev/null 2>&1; then
  if command -v uv >/dev/null 2>&1; then
    exec uv run --quiet --with boto3 python "${SCRIPT_DIR}/set_telegram_webhook.py" "$@"
  fi
  echo "error: boto3 is not installed for ${PYTHON}; run: ${PYTHON} -m pip install boto3" >&2
  exit 1
fi

exec "${PYTHON}" "${SCRIPT_DIR}/set_telegram_webhook.py" "$@"
