output "lambda_function_url" {
  description = "URL publica da Function URL da Lambda webhook (usar no setWebhook do Telegram)."
  value       = aws_lambda_function_url.webhook.function_url
}

output "lambda_function_name" {
  description = "Nome da Lambda webhook."
  value       = aws_lambda_function.webhook.function_name
}

output "sqs_queue_url" {
  description = "URL da fila SQS consumida pelo agente local."
  value       = aws_sqs_queue.bot_queue.url
}

output "sqs_queue_arn" {
  description = "ARN da fila SQS."
  value       = aws_sqs_queue.bot_queue.arn
}

output "allowed_users_parameter_name" {
  description = "Nome do parametro SSM da allowlist dinamica."
  value       = aws_ssm_parameter.allowed_users.name
}

output "webhook_secret_parameter_name" {
  description = "Nome do parametro SSM SecureString com o segredo do webhook."
  value       = aws_ssm_parameter.telegram_webhook_secret.name
}

output "aws_region" {
  description = "Regiao AWS onde a infraestrutura foi provisionada."
  value       = var.aws_region
}
