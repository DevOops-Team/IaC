mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
}
mock_provider "aws" {
  alias = "billing"
}
mock_provider "archive" {}

run "disabled_until_delivery_test" {
  command = plan

  assert {
    condition     = aws_scheduler_schedule.gpu_prices.state == "DISABLED"
    error_message = "실전송 확인 전 새 가격 알림은 비활성으로 배포해야 한다."
  }

  assert {
    condition     = aws_scheduler_schedule.cost.state == "DISABLED"
    error_message = "새 가격 알림 변수가 기존 일일 비용 알림을 바꾸면 안 된다."
  }
}

run "weekday_schedule_and_price_inputs" {
  command = plan
  variables {
    gpu_price_schedule_enabled = true
    schedule_enabled           = true
  }

  assert {
    condition = (
      aws_scheduler_schedule.gpu_prices.state == "ENABLED" &&
      aws_scheduler_schedule.gpu_prices.schedule_expression == "cron(0 9,12,15 ? * MON-FRI *)" &&
      aws_scheduler_schedule.gpu_prices.schedule_expression_timezone == "Asia/Seoul" &&
      aws_scheduler_schedule.cost.schedule_expression == "cron(0 9 * * ? *)" &&
      aws_scheduler_schedule.cost.state == "ENABLED"
    )
    error_message = "가격 알림은 평일09/12/15 KST, 기존 일일 비용 알림은 매일09시를 유지해야 한다."
  }

  assert {
    condition = (
      aws_lambda_function.gpu_prices.environment[0].variables.INSTANCE_TYPE == "g4dn.xlarge" &&
      tomap(jsondecode(aws_lambda_function.gpu_prices.environment[0].variables.AZ_NODE_COUNTS)) == tomap({
        us-east-2a = 5, us-east-2b = 5, us-east-2c = 5
      }) &&
      aws_lambda_function.gpu_prices.environment[0].variables.TEST_HOURS == "3" &&
      aws_lambda_function.gpu_prices.environment[0].variables.EXTRA_HOURS == "1" &&
      aws_lambda_function.gpu_prices.environment[0].variables.MARGIN_POINTS == "5"
    )
    error_message = "GPU15대와 테스트3h/손실1h/여유5%p 입력을 유지해야 한다."
  }
}
