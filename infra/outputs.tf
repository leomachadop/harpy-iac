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

output "power_api_base_url" {
  description = "Base URL for the authenticated /power/* routes (use as HARPY_POWER_API_URL in the host power_watcher)."
  value       = aws_lambda_function_url.webhook.function_url
}

output "power_api_token_parameter_name" {
  description = "SSM SecureString parameter holding the Bearer token for /power/* (HARPY_POWER_API_TOKEN on the host)."
  value       = aws_ssm_parameter.power_api_token.name
}

output "power_state_parameter_name" {
  description = "SSM String parameter holding the power control state JSON."
  value       = aws_ssm_parameter.power_state.name
}

output "sqs_power_delay_queue_url" {
  description = "Dedicated delayed SQS queue for the Tuya switch_1=false consumer."
  value       = aws_sqs_queue.power_delay_queue.url
}

output "sqs_power_delay_queue_arn" {
  description = "Dedicated delayed SQS queue ARN."
  value       = aws_sqs_queue.power_delay_queue.arn
}

output "power_consumer_function_name" {
  description = "Delayed power-cut consumer Lambda name."
  value       = aws_lambda_function.power_consumer.function_name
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
