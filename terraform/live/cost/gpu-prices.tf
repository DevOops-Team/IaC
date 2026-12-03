variable "gpu_price_schedule_enabled" {
  description = "GPU 가격 알림을 평일 09/12/15 KST에 실행. dry-run·실제 전송 확인 후 활성화한다."
  type        = bool
  default     = false
}

locals {
  price_name     = "${local.prefix}-gpu-prices"
  price_topology = local.cfg.eks.topologies.full
  price_azs      = sort(keys(local.cfg.network.subnets))
  price_az_counts = {
    for alias in local.price_topology.clusters :
    local.price_azs[local.cfg.eks.clusters[alias].az_index] => (
      local.price_topology.gpu[alias].training + local.price_topology.gpu[alias].spare
    )
  }
}

resource "aws_cloudwatch_log_group" "gpu_prices" {
  name              = "/aws/lambda/${local.price_name}"
  retention_in_days = 14
}

resource "aws_iam_role" "gpu_prices" {
  name = "${local.price_name}-lambda"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "gpu_prices" {
  role = aws_iam_role.gpu_prices.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ec2:DescribeSpotPriceHistory", Resource = "*", Condition = { StringEquals = { "aws:RequestedRegion" = local.cfg.region } } },
      { Effect = "Allow", Action = "pricing:GetProducts", Resource = "*" },
      { Effect = "Allow", Action = "ssm:GetParameter", Resource = "arn:${data.aws_partition.current.partition}:ssm:${local.cfg.region}:${data.aws_caller_identity.current.account_id}:parameter${local.parameter}" },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.gpu_prices.arn}:*" }
    ]
  })
}

data "archive_file" "gpu_prices" {
  type        = "zip"
  output_path = "${path.module}/artifacts/gpu-prices.zip"
  source {
    content  = file("${path.module}/../../../scripts/cost/gpu_prices.py")
    filename = "gpu_prices.py"
  }
  source {
    content  = file("${path.module}/../../../scripts/cost/daily_cost.py")
    filename = "daily_cost.py"
  }
}

resource "aws_lambda_function" "gpu_prices" {
  function_name                  = local.price_name
  role                           = aws_iam_role.gpu_prices.arn
  runtime                        = "python3.12"
  handler                        = "gpu_prices.handler"
  filename                       = data.archive_file.gpu_prices.output_path
  source_code_hash               = data.archive_file.gpu_prices.output_base64sha256
  memory_size                    = 128
  timeout                        = 120
  reserved_concurrent_executions = 1
  environment {
    variables = {
      PRICE_REGION      = local.cfg.region
      INSTANCE_TYPE     = one(local.price_topology.gpu_instance_types)
      AZ_NODE_COUNTS    = jsonencode(local.price_az_counts)
      TEST_HOURS        = tostring(local.cfg.gpu_price_alerts.test_hours)
      EXTRA_HOURS       = tostring(local.cfg.gpu_price_alerts.extra_hours)
      MARGIN_POINTS     = tostring(local.cfg.gpu_price_alerts.margin_points)
      WEBHOOK_PARAMETER = local.parameter
    }
  }
  lifecycle {
    precondition {
      condition     = local.price_topology.gpu_instance_types == ["g4dn.xlarge"]
      error_message = "GPU 가격 알림은 full의 단일 g4dn.xlarge 기준이다. 유형 변경 시 비교 조건도 검토해야 한다."
    }
  }
  depends_on = [aws_iam_role_policy.gpu_prices, aws_cloudwatch_log_group.gpu_prices]
}

resource "aws_lambda_function_event_invoke_config" "gpu_prices" {
  function_name                = aws_lambda_function.gpu_prices.function_name
  maximum_event_age_in_seconds = 900
  maximum_retry_attempts       = 0
}

resource "aws_scheduler_schedule_group" "gpu_prices" {
  name = local.price_name
}

resource "aws_iam_role" "gpu_price_scheduler" {
  name = "${local.price_name}-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow", Principal = { Service = "scheduler.amazonaws.com" }, Action = "sts:AssumeRole",
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id, "aws:SourceArn" = aws_scheduler_schedule_group.gpu_prices.arn } }
    }]
  })
}

resource "aws_iam_role_policy" "gpu_price_scheduler" {
  role = aws_iam_role.gpu_price_scheduler.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.gpu_prices.arn }]
  })
}

resource "aws_scheduler_schedule" "gpu_prices" {
  name                         = "weekdays-0900-1200-1500-kst"
  group_name                   = aws_scheduler_schedule_group.gpu_prices.name
  schedule_expression          = "cron(0 9,12,15 ? * MON-FRI *)"
  schedule_expression_timezone = "Asia/Seoul"
  state                        = var.gpu_price_schedule_enabled ? "ENABLED" : "DISABLED"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_lambda_function.gpu_prices.arn
    role_arn = aws_iam_role.gpu_price_scheduler.arn
    input    = jsonencode({ source = "gpu-price-schedule" })
    retry_policy {
      maximum_event_age_in_seconds = 900
      maximum_retry_attempts       = 0
    }
  }
  depends_on = [aws_iam_role_policy.gpu_price_scheduler]
}
