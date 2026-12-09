# EKS 이미지 캐시 (GPU-396 · GPU-397, config registry_cache, docs/REGISTRY-CACHE.md).
# EKS 노드가 GHCR 비공개 이미지를 ECR pull-through 캐시로 받는다: 처음 pull 때 ECR이 GHCR에서 가져와 캐시하고,
# 이미지 층은 S3에서 내려와 S3 Gateway 엔드포인트(modules/vpc/endpoint.tf)로 NAT를 거치지 않는다.
# EKS를 내려도 캐시 · 규칙이 남도록 base에 둔다. 노드 쪽 권한(ecr:CreateRepository)은 modules/eks/roles.tf.
locals {
  registry_cache = local.cfg.registry_cache
}

# GHCR 자격 증명 {username, accessToken}. ECR은 이름이 ecr-pullthroughcache/ 로 시작하고
# 기본 키(aws/secretsmanager)로 암호화한 시크릿만 받는다.
resource "aws_secretsmanager_secret" "registry_cache" {
  name        = "ecr-pullthroughcache/${local.registry_cache.prefix}"
  description = "ECR pull-through 캐시가 ${local.registry_cache.upstream}에 로그인할 GitHub 계정 · classic PAT(read:packages). 값은 손으로 넣는다."
}

# 규칙을 만들 때 시크릿에 값이 있어야 해서 자리표시 값을 한 번만 넣는다. write-only라 state에 남지 않고,
# 진짜 토큰은 aws secretsmanager put-secret-value로 새 버전을 만든다 (Terraform은 그 값을 읽거나 되돌리지 않는다).
resource "aws_secretsmanager_secret_version" "registry_cache_placeholder" {
  secret_id                = aws_secretsmanager_secret.registry_cache.id
  secret_string_wo         = jsonencode({ username = "placeholder", accessToken = "placeholder" })
  secret_string_wo_version = 1

  lifecycle {
    ignore_changes = [version_stages]
  }
}

resource "aws_ecr_pull_through_cache_rule" "ghcr" {
  ecr_repository_prefix = local.registry_cache.prefix
  upstream_registry_url = local.registry_cache.upstream
  credential_arn        = aws_secretsmanager_secret.registry_cache.arn

  depends_on = [aws_secretsmanager_secret_version.registry_cache_placeholder]
}

# 캐시 리포지토리는 처음 pull 때 생긴다. 그때 적용할 설정: 태그는 mutable(immutable이면 캐시가 같은 태그를
# 갱신하지 못한다), 리포지토리마다 최근 N개만 남긴다(digest로 받아 태그 없는 이미지 포함).
resource "aws_ecr_repository_creation_template" "ghcr" {
  prefix               = local.registry_cache.prefix
  description          = "ECR pull-through 캐시 (${local.registry_cache.upstream}) 리포지토리"
  applied_for          = ["PULL_THROUGH_CACHE"]
  image_tag_mutability = "MUTABLE"

  lifecycle_policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "최근 ${local.registry_cache.keep_images}개만 남긴다"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = local.registry_cache.keep_images
      }
      action = { type = "expire" }
    }]
  })
}
