resource "aws_sqs_queue" "bot_queue" {
  name                       = "${var.project_name}-queue"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 345600 # 4 days
  receive_wait_time_seconds  = 20     # long polling for the local agent
  visibility_timeout_seconds = 60
}
