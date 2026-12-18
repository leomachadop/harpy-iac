variable "aws_region" {
  description = "Regiao AWS onde todos os recursos serao criados."
  type        = string
  default     = "sa-east-1"
}

variable "project_name" {
  description = "Prefixo usado nos nomes dos recursos (fila, funcao, parametros SSM)."
  type        = string
  default     = "harpy-bot"
}

variable "telegram_bot_token" {
  description = "Token do bot do Telegram (BotFather). Vai para env var da Lambda."
  type        = string
  sensitive   = true
}

variable "telegram_webhook_secret" {
  description = "Secret token do webhook do Telegram, validado no header X-Telegram-Bot-Api-Secret-Token."
  type        = string
  sensitive   = true
}

variable "tuya_base_url" {
  description = "Endpoint da Tuya Cloud API. Western America por padrao."
  type        = string
  default     = "https://openapi.tuyaus.com"

  validation {
    condition     = can(regex("^https://[a-z0-9.-]+$", var.tuya_base_url))
    error_message = "tuya_base_url deve ser uma URL https valida, ex.: https://openapi.tuyaus.com."
  }
}

variable "tuya_client_id" {
  description = "Access ID do projeto na Tuya IoT Platform."
  type        = string
  sensitive   = true
}

variable "tuya_client_secret" {
  description = "Access Secret do projeto na Tuya IoT Platform."
  type        = string
  sensitive   = true
}

variable "tuya_device_id" {
  description = "ID do dispositivo Tuya que liga o PC (switch_1)."
  type        = string
}

variable "allowed_users_json" {
  description = "Allowlist inicial em JSON: {\"<from.id>\": \"<perfil>\"}. Depois da criacao, e atualizada direto no SSM (ignore_changes)."
  type        = string
  sensitive   = true

  validation {
    condition     = can(keys(jsondecode(var.allowed_users_json)))
    error_message = "allowed_users_json deve ser um objeto JSON no formato {\"<from.id>\": \"<perfil>\"}."
  }
}

variable "log_retention_days" {
  description = "Retencao dos logs da Lambda no CloudWatch. Maximo permitido: 7 dias (custo zero)."
  type        = number
  default     = 7

  validation {
    condition     = var.log_retention_days >= 1 && var.log_retention_days <= 7
    error_message = "log_retention_days deve estar entre 1 e 7 para manter o custo zero."
  }
}
