output "trainer_role_arn" {
  description = "training/trainer ServiceAccount의 Pod Identity 역할 ARN."
  value       = module.trainer_role.arn
}

output "trainer_pod_identity_association_id" {
  value = aws_eks_pod_identity_association.trainer.association_id
}

output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "operator_usernames" {
  description = "EKS가 만든 STS 세션 기반 운영자 username. fault 쓰기는 solky 세션에만 묶는다."
  value       = { for name, entry in aws_eks_access_entry.operator : name => entry.user_name }
}

output "cluster_arn" {
  value = aws_eks_cluster.this.arn
}

output "cluster_endpoint" {
  value = aws_eks_cluster.this.endpoint
}

output "cluster_primary_security_group_id" {
  value = aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
}

output "service_ipv4_cidr" {
  value = var.service_ipv4_cidr
}

output "cpu_node_group_name" {
  value = aws_eks_node_group.cpu.node_group_name
}

output "cpu_configuration" {
  value = {
    capacity_type  = aws_eks_node_group.cpu.capacity_type
    instance_types = aws_eks_node_group.cpu.instance_types
    scaling        = aws_eks_node_group.cpu.scaling_config[0]
  }
}

output "managed_gpu_node_groups" {
  description = "고정 GPU 노드그룹 구성 (Karpenter 없음)."
  value = {
    for role, group in aws_eks_node_group.gpu : role => {
      name           = group.node_group_name
      capacity_type  = group.capacity_type
      instance_types = group.instance_types
      scaling        = group.scaling_config[0]
      labels         = group.labels
      taints         = group.taint
      az             = var.cpu_node_az
      user_data      = base64decode(aws_launch_template.gpu[role].user_data)
    }
  }
}

output "cluster_certificate_authority_data" {
  description = "클러스터 API CA (base64, kubeconfig certificate-authority-data)."
  value       = aws_eks_cluster.this.certificate_authority[0].data
}

output "api_access_rule_id" {
  description = "온프레 → EKS API(443) 허용 규칙 ID. 허브 등록이 이것에 의존해 destroy 때 클러스터 안 리소스보다 늦게 지워진다 (GPU-250)."
  value       = aws_vpc_security_group_ingress_rule.onprem_api.id
}

output "admin_access_policy_association_id" {
  description = "관리자 권한 연결(SSO · runner)이 반영된 뒤 생기는 ID. 허브 등록이 이 값이 생긴 뒤에 시작한다 (GPU-414)."
  value       = terraform_data.admin_access_ready.id
}

output "node_registry_cache_policy" {
  description = "노드 역할의 ECR pull-through 캐시 인라인 정책 JSON (GPU-397)."
  value       = local.node_registry_cache_policy
}

output "node_role_inline_policies" {
  description = "노드 역할별 인라인 정책 이름 => JSON."
  value       = { cpu = local.node_inline_policies, gpu = local.node_inline_policies }
}
