# live/eks가 terraform_remote_state로 읽는다. 이름을 바꾸면 live/eks도 같이 고친다.
output "network" {
  description = "VPC · 서브넷 · VPN ID. network.enabled가 false면 null."
  value = local.cfg.network.enabled ? {
    vpc_id             = module.vpc[0].vpc_id
    public_subnet_ids  = module.vpc[0].public_subnet_ids
    private_subnet_ids = module.vpc[0].private_subnet_ids
    vpn_connection_id  = module.vpc[0].vpn_connection_id
  } : null
  depends_on = [terraform_data.vpn_sync]
}

output "checkpoint_bucket" {
  value = { name = module.checkpoint.id, arn = module.checkpoint.arn }
}

output "monitoring_bucket" {
  value = { name = module.monitoring.id, arn = module.monitoring.arn }
}

output "fencing_table" {
  value = { name = module.fencing.name, arn = module.fencing.arn }
}

output "recovery_table" {
  value = { name = module.recovery.name, arn = module.recovery.arn }
}

output "onprem_role_arns" {
  value = module.rolesanywhere.role_arns
}

output "fis_spot_role_arn" {
  description = "GPU-219 Spot 회수 예고 실험 템플릿의 roleArn. 노드/Pod 역할이 아니다."
  value       = aws_iam_role.fis_spot_interruptions.arn
}

output "trust_anchor_arn" {
  description = "처음 CA(primary)의 trust anchor ARN."
  value       = module.rolesanywhere.trust_anchor_arn
}

output "trust_anchor_arns" {
  description = "CA별 trust anchor ARN. helper에는 인증서를 발급한 CA의 anchor를 넘긴다."
  value       = module.rolesanywhere.trust_anchor_arns
}

output "workloads" {
  description = "signing helper 설정용 ARN (자격 증명 아님)."
  value       = module.rolesanywhere.workloads
}

output "registry_cache" {
  description = "EKS 이미지 캐시 (GPU-397). EKS 이미지 주소 = <uri_prefix>/devoops-team/<이미지>."
  value = {
    uri_prefix = "${local.account_id}.dkr.ecr.${local.region}.amazonaws.com/${aws_ecr_pull_through_cache_rule.ghcr.ecr_repository_prefix}"
    secret_arn = aws_secretsmanager_secret.registry_cache.arn
  }
}
