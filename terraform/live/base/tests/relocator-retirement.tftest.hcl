# 실제 Roles Anywhere 모듈의 생성 대상에서 relocator만 제거됐는지 확인한다.
mock_provider "aws" {
  override_during = plan
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }
  mock_resource "aws_rolesanywhere_trust_anchor" {
    defaults = { arn = "arn:aws:rolesanywhere:us-east-2:123456789012:trust-anchor/00000000-0000-0000-0000-000000000000" }
  }
}

# 복구 테이블은 이미 존재하는 영속 자원이다. ARN을 고정해 IAM 모듈 입력을 plan 시점에 확정한다.
override_module {
  target = module.recovery
  outputs = {
    name = "devoops-prod-recovery"
    arn  = "arn:aws:dynamodb:us-east-2:123456789012:table/devoops-prod-recovery"
  }
}

variables {
  ca_certificate_path = "tests/fixtures/mock-ca.pem"
}

run "relocator_has_no_aws_identity" {
  command = plan

  assert {
    condition     = !contains(keys(module.rolesanywhere.role_arns), "relocator") && !contains(keys(module.rolesanywhere.workloads), "relocator") && !contains(keys(local.onprem_policies), "relocator")
    error_message = "relocator는 IAM 역할·profile·정책 생성 대상에서 빠져야 한다."
  }
  assert {
    condition     = toset(keys(module.rolesanywhere.role_arns)) == toset(["backend", "recovery", "multikueue", "db-backup", "mimir", "loki", "tempo"])
    error_message = "다른 워크로드 역할은 유지해야 한다."
  }
}
