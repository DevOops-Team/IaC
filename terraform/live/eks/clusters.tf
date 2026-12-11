# 이번 토폴로지(config eks.topologies)의 클러스터마다 modules/eks를 부른다.
data "aws_iam_roles" "operator" {
  for_each    = toset(["DevOopsMonitoringOperator", "DevOopsGpuFaultOperator"])
  name_regex  = "^AWSReservedSSO_${each.key}_[0-9a-f]+$"
  path_prefix = "/aws-reserved/sso.amazonaws.com/"

  lifecycle {
    postcondition {
      condition     = length(self.arns) == 1
      error_message = "운영자 SSO 역할은 이름별로 정확히 하나 있어야 한다. Permission Set 배정 상태를 확인한다."
    }
  }
}

data "aws_iam_roles" "sso_admin" {
  name_regex  = var.eks_admin_role_name_regex
  path_prefix = "/aws-reserved/sso.amazonaws.com/"
}

locals {
  topology_name = coalesce(var.deployment_profile, local.cfg.eks.topology)
  topology      = local.cfg.eks.topologies[local.topology_name]
  azs           = sort(keys(try(local.network.private_subnet_ids, {})))

  # 클러스터 키 => config clusters (service_cidr · az_index) + 이 토폴로지의 GPU 수량
  clusters = {
    for alias in slice(sort(keys(local.cfg.eks.clusters)), 0, coalesce(var.cluster_count, local.cfg.eks.cluster_count)) :
    alias => merge(local.cfg.eks.clusters[alias], { training = local.cfg.eks.gpu.training, spare = local.cfg.eks.gpu.spare })
  }

  # SSO 관리자 역할은 계정마다 suffix가 달라 패턴으로 찾는다. 없거나 여러 개면 one()이 실패시킨다
  eks_admin_role_arn = one(data.aws_iam_roles.sso_admin.arns)
}

module "eks" {
  source   = "../../modules/eks"
  for_each = local.clusters

  cluster_name       = "${local.name_prefix}-eks-${each.key}"
  kubernetes_version = local.cfg.eks.kubernetes_version
  project_name       = local.cfg.project
  environment        = local.cfg.environment

  checkpoint_bucket_arn = local.base.checkpoint_bucket.arn
  fencing_table_arn     = local.base.fencing_table.arn
  # 노드가 ECR pull-through 캐시 리포지토리를 만들 곳 (live/base/registry.tf, GPU-397)
  registry_cache_repository_arns = ["arn:aws:ecr:${local.region}:${local.account_id}:repository/${local.cfg.registry_cache.prefix}/*"]
  admin_role_arn                 = local.eks_admin_role_arn
  runner_admin_role_arn          = try(local.base.onprem_role_arns["infra-runner"], null)
  operator_access_roles          = { for name, roles in data.aws_iam_roles.operator : name => one(roles.arns) }
  onprem_access_roles = {
    multikueue = { principal_arn = local.base.onprem_role_arns["multikueue"], kubernetes_groups = ["devoops:multikueue"] }
  }

  vpc_id             = try(local.network.vpc_id, null)
  private_subnet_ids = try(local.network.private_subnet_ids, {})
  service_ipv4_cidr  = each.value.service_cidr
  onprem_cidr        = local.cfg.eks.onprem_cidr
  cpu_instance_type  = local.cfg.eks.cpu.instance_type
  cpu_disk_size      = local.cfg.eks.cpu.disk_size
  cpu_node_az        = try(local.azs[each.value.az_index], null)

  gpu_capacity_type       = local.topology.capacity_type
  gpu_instance_types      = local.cfg.eks.gpu.instance_types
  gpu_training_node_count = each.value.training
  gpu_spare_node_count    = each.value.spare
  gpu_bootstrap_roles = toset([
    for role in ["training", "spare"] : role
    if contains(var.gpu_bootstrap_groups, "${each.key}/${role}")
  ])

  depends_on = [terraform_data.require_network]
}
