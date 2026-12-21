locals {
  function_name                = "${var.project_name}-webhook"
  power_consumer_function_name = "${var.project_name}-power-consumer"
}

data "archive_file" "webhook" {
  type        = "zip"
  source_dir  = "${path.module}/../src/webhook"
  output_path = "${path.module}/../build/harpy-bot-webhook.zip"

  excludes = [
    "tests",
    "tests/*",
    "__pycache__",
    "__pycache__/*",
    "*.pyc",
    ".pytest_cache",
    ".pytest_cache/*",
  ]
}

resource "aws_cloudwatch_log_group" "webhook" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "webhook" {
  function_name = local.function_name
  description   = "HarpyBot Telegram webhook: validates the user, powers on the PC via Tuya and enqueues to SQS."
  role          = aws_iam_role.webhook.arn
  runtime       = "python3.13"
  handler       = "handler.lambda_handler"
  architectures = ["x86_64"]
  memory_size   = 128
  timeout       = 15

  filename         = data.archive_file.webhook.output_path
  source_code_hash = data.archive_file.webhook.output_base64sha256

  environment {
    variables = {
      ALLOWED_USERS_PARAM       = aws_ssm_parameter.allowed_users.name
      GROUP_PROFILES_PARAM      = aws_ssm_parameter.group_profiles.name
      WEBHOOK_SECRET_PARAM      = aws_ssm_parameter.telegram_webhook_secret.name
      PARTNER_CHAT_ID           = var.partner_chat_id
      SQS_QUEUE_URL             = aws_sqs_queue.bot_queue.url
      SQS_CONTROL_QUEUE_URL     = aws_sqs_queue.control_queue.url
      SQS_POWER_DELAY_QUEUE_URL = aws_sqs_queue.power_delay_queue.url
      POWER_STATE_PARAM         = aws_ssm_parameter.power_state.name
      POWER_API_TOKEN_PARAM     = aws_ssm_parameter.power_api_token.name
      TELEGRAM_BOT_TOKEN        = var.telegram_bot_token
      TELEGRAM_API_BASE         = "https://api.telegram.org"
      TUYA_BASE_URL             = var.tuya_base_url
      TUYA_CLIENT_ID            = var.tuya_client_id
      TUYA_CLIENT_SECRET        = var.tuya_client_secret
      TUYA_DEVICE_ID            = var.tuya_device_id
      LOG_LEVEL                 = "INFO"
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.webhook,
    aws_iam_role_policy.webhook,
  ]
}

# Public Function URL (authorization_type NONE). Never use API Gateway (cost).
resource "aws_lambda_function_url" "webhook" {
  function_name      = aws_lambda_function.webhook.function_name
  authorization_type = "NONE"
}

# Function URL with NONE requires both public invocation permissions.
# depends_on avoids concurrent AddPermission with Function URL creation (409).
resource "aws_lambda_permission" "function_url_invoke_url" {
  statement_id           = "AllowFunctionUrlInvokeUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.webhook.function_name
  principal              = "*"
  function_url_auth_type = "NONE"

  depends_on = [aws_lambda_function_url.webhook]
}

resource "aws_lambda_permission" "function_url_invoke_function" {
  statement_id             = "AllowFunctionUrlInvokeFunction"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.webhook.function_name
  principal                = "*"
  invoked_via_function_url = true

  depends_on = [aws_lambda_function_url.webhook]
}

# Delayed power-cut consumer: triggered by the dedicated power delay queue,
# re-checks /harpy-bot/power-state and only then sends switch_1=false to Tuya.
resource "aws_cloudwatch_log_group" "power_consumer" {
  name              = "/aws/lambda/${local.power_consumer_function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "power_consumer" {
  function_name = local.power_consumer_function_name
  description   = "HarpyBot delayed power cut: verifies power state and turns Tuya switch_1 off."
  role          = aws_iam_role.power_consumer.arn
  runtime       = "python3.13"
  handler       = "power_consumer.lambda_handler"
  architectures = ["x86_64"]
  memory_size   = 128
  timeout       = 15

  filename         = data.archive_file.webhook.output_path
  source_code_hash = data.archive_file.webhook.output_base64sha256

  environment {
    variables = {
      POWER_STATE_PARAM  = aws_ssm_parameter.power_state.name
      TUYA_BASE_URL      = var.tuya_base_url
      TUYA_CLIENT_ID     = var.tuya_client_id
      TUYA_CLIENT_SECRET = var.tuya_client_secret
      TUYA_DEVICE_ID     = var.tuya_device_id
      LOG_LEVEL          = "INFO"
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.power_consumer,
    aws_iam_role_policy.power_consumer,
  ]
}

resource "aws_lambda_event_source_mapping" "power_delay_consumer" {
  event_source_arn = aws_sqs_queue.power_delay_queue.arn
  function_name    = aws_lambda_function.power_consumer.arn
  batch_size       = 1

  depends_on = [aws_iam_role_policy.power_consumer]
}
