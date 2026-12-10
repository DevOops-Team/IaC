# GPU-341: 인증 주체를 복구하되 GPU 노드 종료 외 권한을 되살리지 않는다.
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

run "relocator_has_termination_only_identity" {
  command = plan

  assert {
    condition     = contains(keys(module.rolesanywhere.role_arns), "relocator") && module.rolesanywhere.workloads["relocator"].certificate_subject == "devoops-prod-relocator"
    error_message = "relocator 역할·profile은 기존 인증서 CN과 연결돼야 한다."
  }
  assert {
    condition     = toset(keys(module.rolesanywhere.role_arns)) == toset(["backend", "recovery", "relocator", "multikueue", "db-backup", "mimir", "loki", "tempo", "site-evidence", "infra-runner"])
    error_message = "다른 워크로드 역할은 유지해야 한다."
  }
  assert {
    condition     = length(local.onprem_policies.relocator.statements) == 1 && local.onprem_policies.relocator.statements[0].Action == "ec2:TerminateInstances" && local.onprem_policies.relocator.statements[0].Resource == "arn:aws:ec2:us-east-2:123456789012:instance/*"
    error_message = "현재 계정·리전 인스턴스 종료만 허용해야 한다."
  }
  assert {
    condition = toset(local.onprem_policies.relocator.statements[0].Condition.StringEquals["aws:ResourceTag/eks:nodegroup-name"]) == toset([
      "devoops-prod-eks-a-gpu-training", "devoops-prod-eks-a-gpu-spare",
      "devoops-prod-eks-b-gpu-training", "devoops-prod-eks-b-gpu-spare",
      "devoops-prod-eks-c-gpu-training", "devoops-prod-eks-c-gpu-spare",
    ])
    error_message = "A/B/C 학습·예비 GPU 노드그룹만 정확히 허용해야 한다."
  }
}
