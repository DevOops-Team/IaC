# AWS 자원 없이 ECR pull-through 캐시(GPU-397) 구성을 검증한다.
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "947027666399" }
  }
  # 규칙의 credential_arn은 ARN 형식 검사를 하므로 mock 시크릿에도 실제 형식의 ARN을 준다
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-2:947027666399:secret:ecr-pullthroughcache/ghcr-AbCdEf" }
  }
}

# 인증서 파일/실제 Roles Anywhere를 읽지 않는다. 이번 검증 대상은 이미지 캐시다.
override_module {
  target = module.rolesanywhere
  outputs = {
    role_arns         = {}
    trust_anchor_arn  = "arn:aws:rolesanywhere:us-east-2:947027666399:trust-anchor/mock"
    trust_anchor_arns = {}
    workloads         = {}
  }
}

variables {
  environment         = "prod"
  ca_certificate_path = "unused-by-overridden-module.pem"
}

run "ghcr_cache_rule_uses_prefixed_secret" {
  command = apply

  assert {
    condition     = aws_secretsmanager_secret.registry_cache.name == "ecr-pullthroughcache/ghcr"
    error_message = "ECR은 ecr-pullthroughcache/ 로 시작하는 시크릿만 캐시 자격 증명으로 받는다."
  }

  assert {
    condition     = aws_secretsmanager_secret.registry_cache.kms_key_id == null
    error_message = "캐시 시크릿은 기본 키(aws/secretsmanager)만 된다. CMK를 지정하면 안 된다."
  }

  assert {
    condition = (
      aws_ecr_pull_through_cache_rule.ghcr.ecr_repository_prefix == "ghcr" &&
      aws_ecr_pull_through_cache_rule.ghcr.upstream_registry_url == "ghcr.io" &&
      aws_ecr_pull_through_cache_rule.ghcr.credential_arn == aws_secretsmanager_secret.registry_cache.arn
    )
    error_message = "규칙은 ghcr.io를 접두어 ghcr로 캐시하고 위 시크릿으로 인증해야 한다."
  }

  assert {
    condition = (
      aws_ecr_repository_creation_template.ghcr.prefix == "ghcr" &&
      toset(aws_ecr_repository_creation_template.ghcr.applied_for) == toset(["PULL_THROUGH_CACHE"]) &&
      aws_ecr_repository_creation_template.ghcr.image_tag_mutability == "MUTABLE"
    )
    error_message = "캐시 리포지토리 템플릿은 ghcr 접두어에만, 태그는 mutable이어야 한다(immutable이면 캐시가 태그를 갱신하지 못한다)."
  }

  assert {
    condition = alltrue([
      for rule in jsondecode(aws_ecr_repository_creation_template.ghcr.lifecycle_policy).rules :
      rule.selection.countType == "imageCountMoreThan" && rule.selection.countNumber == 5 && rule.selection.tagStatus == "any"
    ])
    error_message = "trainer가 버전당 약 3.7GB라 캐시는 리포지토리마다 최근 5개만 남겨야 한다(digest로 받은 태그 없는 이미지 포함)."
  }

  assert {
    condition     = output.registry_cache.uri_prefix == "947027666399.dkr.ecr.us-east-2.amazonaws.com/ghcr"
    error_message = "EKS 이미지 주소의 앞부분(<계정>.dkr.ecr.<리전>.amazonaws.com/ghcr)을 출력해야 한다."
  }
}
