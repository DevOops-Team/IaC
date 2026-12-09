# ECR pull-through 캐시 (GPU-396 / GPU-397). EKS GPU 노드가 GHCR 이미지를 NAT로 받지 않게
# 같은 계정 · 리전 ECR 캐시를 거쳐 받는다. 이미지 층은 S3 Gateway 엔드포인트로 내려온다.
# EKS를 내려도 캐시와 규칙이 남도록 base에 둔다. 절차 · 토큰 교체: docs/ECR-PULL-THROUGH-CACHE.md
#
# GHCR 토큰 값은 Terraform이 다루지 않는다: 시크릿 껍데기만 만들고 값은 put-secret-value로 손으로 넣는다.
# aws_secretsmanager_secret_version을 두지 않으므로 토큰이 Git · state에 남지 않고, 값 교체도 plan에 안 잡힌다.
locals {
  ecr_cache = local.cfg.ecr_cache
}

# 이름은 ecr-pullthroughcache/ 로 시작해야 한다 (ECR 제약). 키: username, accessToken.
# 암호화는 기본 키(aws/secretsmanager)만 된다 → kms_key_id를 두지 않는다.
resource "aws_secretsmanager_secret" "ghcr_pull_through_cache" {
  name                    = local.ecr_cache.secret_name
  description             = "ECR pull-through cache credential for ${local.ecr_cache.upstream_registry_url} (GPU-397). Value set out-of-band; see terraform/docs/ECR-PULL-THROUGH-CACHE.md"
  recovery_window_in_days = 7
}

resource "aws_ecr_pull_through_cache_rule" "ghcr" {
  ecr_repository_prefix = local.ecr_cache.prefix
  upstream_registry_url = local.ecr_cache.upstream_registry_url
  credential_arn        = aws_secretsmanager_secret.ghcr_pull_through_cache.arn
}

# 캐시가 처음 pull할 때 만드는 ghcr/* 리포지토리의 설정.
# 태그는 MUTABLE: IMMUTABLE이면 캐시가 같은 태그의 새 digest를 갱신하지 못한다.
# trainer가 버전당 약 3.7GB라 최근 N개 이미지만 남긴다.
resource "aws_ecr_repository_creation_template" "ghcr" {
  prefix               = local.ecr_cache.prefix
  description          = "GHCR pull-through cache repositories (GPU-397)"
  applied_for          = ["PULL_THROUGH_CACHE"]
  image_tag_mutability = "MUTABLE"

  encryption_configuration {
    encryption_type = "AES256"
  }

  lifecycle_policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "keep last ${local.ecr_cache.keep_images} images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = local.ecr_cache.keep_images
      }
      action = { type = "expire" }
    }]
  })
}

output "ecr_cache" {
  description = "ECR pull-through 캐시 (GPU-397). 이미지 주소: <registry>/<prefix>/<ghcr 경로>"
  value = {
    registry   = "${local.account_id}.dkr.ecr.${local.region}.amazonaws.com"
    prefix     = aws_ecr_pull_through_cache_rule.ghcr.ecr_repository_prefix
    secret_arn = aws_secretsmanager_secret.ghcr_pull_through_cache.arn
  }
}
