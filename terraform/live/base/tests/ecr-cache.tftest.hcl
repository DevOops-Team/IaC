# AWS 자원 없이 ECR pull-through 캐시(GPU-397) 규칙 · 시크릿 · 생성 템플릿을 검증한다.
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "947027666399" }
  }
}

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

run "ghcr_pull_through_cache" {
  command = plan

  assert {
    condition = (
      aws_ecr_pull_through_cache_rule.ghcr.ecr_repository_prefix == "ghcr" &&
      aws_ecr_pull_through_cache_rule.ghcr.upstream_registry_url == "ghcr.io"
    )
    error_message = "캐시 규칙은 ghcr.io를 접두어 ghcr로 받아야 한다 (Gitops 이미지 주소 …/ghcr/devoops-team/<이미지>)."
  }

  assert {
    condition     = startswith(aws_secretsmanager_secret.ghcr_pull_through_cache.name, "ecr-pullthroughcache/")
    error_message = "시크릿 이름은 ecr-pullthroughcache/로 시작해야 한다 (ECR 제약)."
  }

  assert {
    condition = (
      aws_ecr_repository_creation_template.ghcr.prefix == "ghcr" &&
      toset(aws_ecr_repository_creation_template.ghcr.applied_for) == toset(["PULL_THROUGH_CACHE"]) &&
      aws_ecr_repository_creation_template.ghcr.image_tag_mutability == "MUTABLE" &&
      jsondecode(aws_ecr_repository_creation_template.ghcr.lifecycle_policy).rules[0].selection.countNumber == 5
    )
    error_message = "생성 템플릿은 캐시 리포지토리에만, MUTABLE 태그로, 최근 5개 이미지만 남겨야 한다."
  }
}
