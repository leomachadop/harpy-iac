data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "webhook" {
  name               = "${var.project_name}-webhook-role"
  description        = "Role for the HarpyBot webhook Lambda."
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Least-privilege permissions:
# - ssm:GetParameter only on the parameters configured for the Lambda
# - ssm:PutParameter only on /harpy-bot/power-state
# - sqs:SendMessage only on harpy-bot-queue, harpy-bot-control-queue and the
#   dedicated power delay queue
# - logs:CreateLogStream/PutLogEvents only on the Lambda's own log group
data "aws_iam_policy_document" "webhook" {
  statement {
    sid     = "ReadSsmParameters"
    effect  = "Allow"
    actions = ["ssm:GetParameter"]

    resources = [
      aws_ssm_parameter.allowed_users.arn,
      aws_ssm_parameter.group_profiles.arn,
      aws_ssm_parameter.telegram_webhook_secret.arn,
      aws_ssm_parameter.power_api_token.arn,
      aws_ssm_parameter.power_state.arn,
    ]
  }

  statement {
    sid       = "WritePowerState"
    effect    = "Allow"
    actions   = ["ssm:PutParameter"]
    resources = [aws_ssm_parameter.power_state.arn]
  }

  statement {
    sid       = "SendToBotQueue"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.bot_queue.arn]
  }

  statement {
    sid       = "SendToControlQueue"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.control_queue.arn]
  }

  statement {
    sid       = "SendToPowerDelayQueue"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.power_delay_queue.arn]
  }

  statement {
    sid       = "WriteOwnLogs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.webhook.arn}:*"]
  }
}

resource "aws_iam_role_policy" "webhook" {
  name   = "${var.project_name}-webhook-policy"
  role   = aws_iam_role.webhook.id
  policy = data.aws_iam_policy_document.webhook.json
}

# Power consumer Lambda: consumes the dedicated delayed queue, verifies the
# power state and sends switch_1=false to Tuya.
resource "aws_iam_role" "power_consumer" {
  name               = "${var.project_name}-power-consumer-role"
  description        = "Role for the HarpyBot delayed power-cut consumer Lambda."
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

data "aws_iam_policy_document" "power_consumer" {
  statement {
    sid       = "ReadWritePowerState"
    effect    = "Allow"
    actions   = ["ssm:GetParameter", "ssm:PutParameter"]
    resources = [aws_ssm_parameter.power_state.arn]
  }

  statement {
    sid    = "ConsumePowerDelayQueue"
    effect = "Allow"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes",
      "sqs:ChangeMessageVisibility",
    ]
    resources = [aws_sqs_queue.power_delay_queue.arn]
  }

  statement {
    sid       = "WriteOwnLogs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.power_consumer.arn}:*"]
  }
}

resource "aws_iam_role_policy" "power_consumer" {
  name   = "${var.project_name}-power-consumer-policy"
  role   = aws_iam_role.power_consumer.id
  policy = data.aws_iam_policy_document.power_consumer.json
}
