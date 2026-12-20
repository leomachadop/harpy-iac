resource "aws_sqs_queue" "bot_queue" {
  name                       = "${var.project_name}-queue"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 345600 # 4 days
  receive_wait_time_seconds  = 20     # long polling for the local agent
  visibility_timeout_seconds = 60
}

# Out-of-band control queue for immediate commands such as /stop. The webhook
# Lambda writes here instead of the main queue so the local agent can react
# while a long Hermes turn blocks the main poll loop. Short retention keeps
# stale stop requests from being delivered after the PC was off.
resource "aws_sqs_queue" "control_queue" {
  name                       = "${var.project_name}-control-queue"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 60 # stale stop requests expire quickly
  receive_wait_time_seconds  = 20 # long polling for the local agent listener
  visibility_timeout_seconds = 30
}
