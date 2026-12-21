variable "aws_region" {
  description = "AWS region where all resources will be created."
  type        = string
  default     = "sa-east-1"
}

variable "project_name" {
  description = "Prefix used in resource names (queue, function, SSM parameters)."
  type        = string
  default     = "harpy-bot"
}

variable "telegram_bot_token" {
  description = "Telegram bot token (BotFather). Passed to the Lambda as an environment variable."
  type        = string
  sensitive   = true
}

variable "telegram_webhook_secret" {
  description = "Telegram webhook secret token, validated against the X-Telegram-Bot-Api-Secret-Token header."
  type        = string
  sensitive   = true
}

variable "tuya_base_url" {
  description = "Tuya Cloud API endpoint. Western America by default."
  type        = string
  default     = "https://openapi.tuyaus.com"

  validation {
    condition     = can(regex("^https://[a-z0-9.-]+$", var.tuya_base_url))
    error_message = "tuya_base_url must be a valid https URL, e.g. https://openapi.tuyaus.com."
  }
}

variable "tuya_client_id" {
  description = "Tuya IoT Platform project Access ID."
  type        = string
  sensitive   = true
}

variable "tuya_client_secret" {
  description = "Tuya IoT Platform project Access Secret."
  type        = string
  sensitive   = true
}

variable "tuya_device_id" {
  description = "Tuya device ID that powers on the PC (switch_1)."
  type        = string
}

variable "allowed_users_json" {
  description = "Initial JSON allowlist: {\"<from.id>\": \"<profile>\"} (e.g. admin, guest, partner, casa). After creation it is updated directly in SSM (ignore_changes)."
  type        = string
  sensitive   = true

  validation {
    condition     = can(keys(jsondecode(var.allowed_users_json)))
    error_message = "allowed_users_json must be a JSON object in the format {\"<from.id>\": \"<profile>\"}."
  }
}

variable "partner_chat_id" {
  description = "Optional Telegram chat_id of the partner's private chat, routed to the partner profile. Leave empty to disable partner routing."
  type        = string
  default     = ""
  sensitive   = true

  validation {
    condition     = var.partner_chat_id == "" || can(regex("^-?[0-9]+$", var.partner_chat_id))
    error_message = "partner_chat_id must be empty or an integer Telegram chat ID."
  }
}

variable "group_profiles_json" {
  description = "Optional JSON map of group/supergroup chat_id to profile: {\"<chat_id>\": \"<profile>\"} (e.g. a private forum mapped to admin). Unmapped groups use casa. After creation it is updated directly in SSM (ignore_changes)."
  type        = string
  default     = "{}"
  sensitive   = true

  validation {
    condition     = can(keys(jsondecode(var.group_profiles_json)))
    error_message = "group_profiles_json must be a JSON object in the format {\"<chat_id>\": \"<profile>\"}."
  }
}

variable "log_retention_days" {
  description = "CloudWatch retention for Lambda logs. Maximum allowed: 7 days (zero cost)."
  type        = number
  default     = 7

  validation {
    condition     = var.log_retention_days >= 1 && var.log_retention_days <= 7
    error_message = "log_retention_days must be between 1 and 7 to keep cost at zero."
  }
}

variable "power_api_token" {
  description = "Initial value for the /harpy-bot/power-api-token SSM SecureString, used as Bearer token by the /power/* routes. Use a random value of at least 24 characters; after creation it is updated directly in SSM (ignore_changes)."
  type        = string
  sensitive   = true

  validation {
    condition     = var.power_api_token == "" || length(var.power_api_token) >= 16
    error_message = "power_api_token must be empty (not configured yet) or at least 16 characters."
  }
}
