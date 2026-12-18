# Allowlist dinamica de usuarios. O valor e atualizado fora do Terraform
# (aws ssm put-parameter --overwrite), por isso ignore_changes = [value].
resource "aws_ssm_parameter" "allowed_users" {
  name        = "/${var.project_name}/allowed-users"
  description = "Allowlist dinamica do HarpyBot: {\"<from.id>\": \"<perfil>\"}"
  type        = "String"
  tier        = "Standard"
  value       = var.allowed_users_json

  lifecycle {
    ignore_changes = [value]
  }
}

# Segredo compartilhado com o Telegram (secret_token do setWebhook).
resource "aws_ssm_parameter" "telegram_webhook_secret" {
  name        = "/${var.project_name}/telegram-webhook-secret"
  description = "Secret token do webhook do Telegram validado no header X-Telegram-Bot-Api-Secret-Token"
  type        = "SecureString"
  tier        = "Standard"
  value       = var.telegram_webhook_secret
}
