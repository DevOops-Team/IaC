# mock provider라 AWS 자원을 만들지 않고 토폴로지만 검사한다.
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-2" }
  }
  mock_data "aws_iam_roles" {
    defaults = {
      arns = ["arn:aws:iam::123456789012:role/aws-reserved/sso.amazonaws.com/AWSReservedSSO_AdministratorAccess_test"]
    }
  }
}

# live/base의 출력 (live/eks/base.tf). 실제 S3 state를 읽지 않는다.
override_data {
  target = data.terraform_remote_state.base
  values = {
    outputs = {
      network = {
        vpc_id            = "vpc-0123456789abcdef0"
        public_subnet_ids = {}
        private_subnet_ids = {
          us-east-2a = "subnet-0aaaaaaaaaaaaaaaa"
          us-east-2b = "subnet-0bbbbbbbbbbbbbbbb"
          us-east-2c = "subnet-0cccccccccccccccc"
        }
        vpn_connection_id = "vpn-0123456789abcdef0"
      }
      checkpoint_bucket = { name = "devoops-prod-ckpt-123456789012-us-east-2", arn = "arn:aws:s3:::devoops-prod-ckpt-123456789012-us-east-2" }
      fencing_table     = { name = "devoops-prod-fencing", arn = "arn:aws:dynamodb:us-east-2:123456789012:table/devoops-prod-fencing" }
      onprem_role_arns = {
        multikueue = "arn:aws:iam::123456789012:role/devoops-prod-onprem-multikueue"
      }
    }
  }
}

# 허브 등록(hub.tf)의 Kubernetes도 mock으로 대체한다.
mock_provider "kubernetes" {
  alias = "onprem"
}
mock_provider "kubernetes" {
  alias = "eks_a"
}
mock_provider "kubernetes" {
  alias = "eks_b"
}
mock_provider "kubernetes" {
  alias = "eks_c"
}

run "default_three_fixed_spot_gpu_clusters" {
  command = plan

  assert {
    condition     = toset(keys(output.eks_clusters)) == toset(["a", "b", "c"])
    error_message = "프로필을 지정하지 않은 기본 구성은 EKS A/B/C 세 개여야 한다."
  }

  assert {
    condition = alltrue([
      for alias, cluster in output.eks_clusters :
      cluster.name == "devoops-prod-eks-${alias}" &&
      cluster.cpu_node_group == "devoops-prod-eks-${alias}-cpu" &&
      cluster.cpu.capacity_type == "ON_DEMAND" &&
      cluster.cpu.scaling.min_size == 1 && cluster.cpu.scaling.desired_size == 1 && cluster.cpu.scaling.max_size == 1 &&
      toset(keys(cluster.gpu_node_groups)) == toset(["training", "spare"])
    ])
    error_message = "클러스터마다 CPU 그룹과 학습 · 예비 GPU 그룹이 따로 있어야 한다."
  }

  assert {
    condition = alltrue(flatten([
      for alias, cluster in output.eks_clusters : [
        for role, group in cluster.gpu_node_groups :
        group.capacity_type == "SPOT" &&
        toset(group.instance_types) == toset(["g4dn.xlarge"]) &&
        group.scaling.min_size == (role == "training" ? 4 : 1) &&
        group.scaling.desired_size == group.scaling.min_size &&
        group.scaling.max_size == group.scaling.min_size &&
        group.az == "us-east-2${alias}"
      ]
    ]))
    error_message = "GPU 그룹은 클러스터 AZ에 학습 4 + 예비 1대 고정 Spot, g4dn.xlarge만 써야 한다(전체 60 vCPU)."
  }

  assert {
    condition = alltrue([
      for cluster in values(output.eks_clusters) :
      cluster.gpu_node_groups.training.labels["devoops/gpu"] == "true" &&
      !contains(keys(cluster.gpu_node_groups.training.labels), "devoops/spare") &&
      cluster.gpu_node_groups.spare.labels["devoops/spare"] == "true" &&
      length([for t in cluster.gpu_node_groups.training.taints : t if t.key == "devoops/spare"]) == 0 &&
      length([for t in cluster.gpu_node_groups.spare.taints : t if t.key == "devoops/spare" && t.effect == "NO_SCHEDULE"]) == 1
    ])
    error_message = "spare 라벨 · taint는 예비 그룹에만 있어야 한다."
  }

  assert {
    condition     = length(distinct([for cluster in values(output.eks_clusters) : cluster.service_cidr])) == 3
    error_message = "클러스터마다 Service CIDR이 달라야 한다."
  }

  assert {
    condition = length([
      for t in yamldecode(output.gpu_bootstrap.device_plugin_values).tolerations : t
      if t.key == "devoops/spare" && t.value == "true"
    ]) == 1
    error_message = "NVIDIA plugin은 예비 노드 taint를 허용해야 한다."
  }
}

run "bootstrap_only_selected_new_roles" {
  command = plan

  variables {
    gpu_bootstrap_groups = ["b/spare", "c/training"]
  }

  assert {
    condition = alltrue(flatten([
      for alias, cluster in output.eks_clusters : [
        for role, group in cluster.gpu_node_groups :
        group.scaling.min_size == (contains(["b/spare", "c/training"], "${alias}/${role}") ? 0 : (role == "training" ? 4 : 1)) &&
        group.scaling.desired_size == group.scaling.min_size &&
        group.scaling.max_size == (role == "training" ? 4 : 1) &&
        group.az == "us-east-2${alias}" &&
        toset(group.instance_types) == toset(["g4dn.xlarge"]) &&
        group.capacity_type == "SPOT"
      ]
    ]))
    error_message = "초기 생성 대상으로 고른 역할만 0대여야 하며 기존 그룹·최대 수량·AZ·Spot 유형은 유지해야 한다."
  }
}

run "two_cluster_test_without_autoscaling" {
  command = plan

  variables {
    deployment_profile = "spot"
    cluster_count      = 2
  }

  assert {
    condition     = toset(keys(output.eks_clusters)) == toset(["a", "b"])
    error_message = "test는 A와 B만 만들어야 한다."
  }

  assert {
    condition = alltrue([
      for cluster in values(output.eks_clusters) :
      toset(keys(cluster.gpu_node_groups)) == toset(["training", "spare"]) &&
      alltrue([
        for role, group in cluster.gpu_node_groups :
        toset(group.instance_types) == toset(["g4dn.xlarge"]) &&
        group.capacity_type == "SPOT" &&
        group.scaling.min_size == (role == "training" ? 4 : 1) &&
        group.scaling.desired_size == group.scaling.min_size &&
        group.scaling.max_size == group.scaling.min_size
      ])
    ])
    error_message = "test A/B는 각각 g4dn.xlarge Spot 학습 4 + 예비 1대, 총 GPU 10대(40 vCPU)여야 한다."
  }

  assert {
    condition = alltrue(flatten([
      for cluster in values(output.eks_clusters) : [
        for group in values(cluster.gpu_node_groups) :
        strcontains(group.user_data, "Content-Type: multipart/mixed") &&
        strcontains(group.user_data, "Content-Type: application/node.eks.aws") &&
        strcontains(group.user_data, "kind: NodeConfig") &&
        strcontains(group.user_data, "strategy: RAID0")
      ]
    ]))
    error_message = "GPU 노드는 nodeadm localStorage RAID0으로 로컬 NVMe를 써야 한다 (GPU-235)."
  }

  assert {
    condition = alltrue([for cluster in values(output.eks_clusters) :
      cluster.cpu.capacity_type == "ON_DEMAND" &&
      toset(cluster.cpu.instance_types) == toset(["t3.large"]) &&
      cluster.cpu.scaling.min_size == 1 && cluster.cpu.scaling.desired_size == 1 && cluster.cpu.scaling.max_size == 1
    ])
    error_message = "test 두 클러스터 모두 시스템 CPU 그룹이 있어야 한다."
  }
}

run "ondemand_three_clusters" {
  command = plan
  variables { deployment_profile = "ondemand" }
  assert {
    condition = length(output.eks_clusters) == 3 && alltrue(flatten([
      for c in values(output.eks_clusters) : [for role, g in c.gpu_node_groups :
        g.capacity_type == "ON_DEMAND" && toset(g.instance_types) == toset(["g4dn.xlarge"]) &&
        g.scaling.desired_size == (role == "training" ? 4 : 1)
      ]
    ]))
    error_message = "On-Demand도 A/B/C 각 학습4·예비1 및 xlarge 유형을 유지해야 한다."
  }
}
run "single_cluster_numeric_override" {
  command = plan
  variables { cluster_count = 1 }
  assert {
    condition     = keys(output.eks_clusters) == ["a"]
    error_message = "수량1은 A만 생성해야 한다."
  }
}
