# Dynamic user allowlist. The value is updated outside Terraform
# (aws ssm put-parameter --overwrite), hence ignore_changes = [value].
resource "aws_ssm_parameter" "allowed_users" {
  name        = "/${var.project_name}/allowed-users"
  description = "HarpyBot dynamic allowlist: {\"<from.id>\": \"<profile>\"}"
  type        = "String"
  tier        = "Standard"
  value       = var.allowed_users_json

  lifecycle {
    ignore_changes = [value]
  }
}

# Shared secret with Telegram (setWebhook secret_token).
resource "aws_ssm_parameter" "telegram_webhook_secret" {
  name        = "/${var.project_name}/telegram-webhook-secret"
  description = "Telegram webhook secret token validated against the X-Telegram-Bot-Api-Secret-Token header"
  type        = "SecureString"
  tier        = "Standard"
  value       = var.telegram_webhook_secret
}

# Optional supergroup chat routing map: {"<chat_id>": "<profile>"}. Groups not
# listed here keep the default "casa" profile. The value is updated outside
# Terraform (aws ssm put-parameter --overwrite), hence ignore_changes = [value].
resource "aws_ssm_parameter" "group_profiles" {
  name        = "/${var.project_name}/group-profiles"
  description = "HarpyBot supergroup chat routing: {\"<chat_id>\": \"<profile>\"} (unmapped groups use casa)"
  type        = "String"
  tier        = "Standard"
  value       = var.group_profiles_json

  lifecycle {
    ignore_changes = [value]
  }
}

# Bearer token validated (constant-time) by the /power/schedule-off and
# /power/cancel-off routes. The value is never committed; rotate directly in
# SSM (ignore_changes) and update HARPY_POWER_API_TOKEN on the host watcher.
resource "aws_ssm_parameter" "power_api_token" {
  name        = "/${var.project_name}/power-api-token"
  description = "Bearer token for the authenticated /power/* routes (compared with hmac.compare_digest)"
  type        = "SecureString"
  tier        = "Standard"
  value       = var.power_api_token

  lifecycle {
    ignore_changes = [value]
  }
}

# Power control state JSON shared by the webhook Lambda, the power routes and
# the delayed power-cut consumer Lambda:
# active_request_id, status (requested|scheduled|cancelled|completed),
# requested_at, cancelled_at, updated_at.
resource "aws_ssm_parameter" "power_state" {
  name        = "/${var.project_name}/power-state"
  description = "HarpyBot power control state JSON (updated outside Terraform; ignore_changes)"
  type        = "String"
  tier        = "Standard"
  value       = "{}"

  lifecycle {
    ignore_changes = [value]
  }
}
