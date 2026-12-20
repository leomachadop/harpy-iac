output "lambda_function_url" {
  description = "Public URL of the webhook Lambda Function URL (use in Telegram setWebhook)."
  value       = aws_lambda_function_url.webhook.function_url
}

output "lambda_function_name" {
  description = "Webhook Lambda name."
  value       = aws_lambda_function.webhook.function_name
}

output "sqs_queue_url" {
  description = "SQS queue URL consumed by the local agent."
  value       = aws_sqs_queue.bot_queue.url
}

output "sqs_queue_arn" {
  description = "SQS queue ARN."
  value       = aws_sqs_queue.bot_queue.arn
}

output "sqs_control_queue_url" {
  description = "Out-of-band SQS control queue URL consumed by the local agent for immediate commands (/stop)."
  value       = aws_sqs_queue.control_queue.url
}

output "sqs_control_queue_arn" {
  description = "Out-of-band SQS control queue ARN."
  value       = aws_sqs_queue.control_queue.arn
}

output "allowed_users_parameter_name" {
  description = "SSM parameter name for the dynamic allowlist."
  value       = aws_ssm_parameter.allowed_users.name
}

output "webhook_secret_parameter_name" {
  description = "SSM SecureString parameter name holding the webhook secret."
  value       = aws_ssm_parameter.telegram_webhook_secret.name
}

output "aws_region" {
  description = "AWS region where the infrastructure was provisioned."
  value       = var.aws_region
}
