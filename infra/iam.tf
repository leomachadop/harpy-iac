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
# - ssm:GetParameter only on the 3 parameters used by the Lambda
# - sqs:SendMessage only on the harpy-bot-queue and harpy-bot-control-queue queues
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
    ]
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
