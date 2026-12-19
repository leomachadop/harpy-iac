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
