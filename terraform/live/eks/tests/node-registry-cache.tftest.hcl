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

# GPU-397: 노드가 ECR pull-through 캐시를 처음 받을 때 캐시 리포지토리를 만들 수 있어야 한다.
# AmazonEC2ContainerRegistryPullOnly에는 ecr:BatchImportUpstreamImage만 있고 ecr:CreateRepository가 없다.
run "node_roles_can_create_cache_repositories" {
  command = plan

  assert {
    condition = alltrue([
      for cluster in values(module.eks) : alltrue([
        for statement in jsondecode(cluster.node_registry_cache_policy).Statement :
        statement.Effect == "Allow" &&
        toset(flatten([statement.Action])) == toset(["ecr:CreateRepository"]) &&
        toset(flatten([statement.Resource])) == toset(["arn:aws:ecr:us-east-2:123456789012:repository/ghcr/*"])
      ])
    ])
    error_message = "CPU · GPU 노드 역할은 ghcr/ 캐시 리포지토리에만 ecr:CreateRepository를 가져야 한다."
  }

  assert {
    condition = alltrue([
      for cluster in values(module.eks) :
      toset(keys(cluster.node_role_inline_policies.cpu)) == toset(["registry-cache"]) &&
      toset(keys(cluster.node_role_inline_policies.gpu)) == toset(["registry-cache"])
    ])
    error_message = "캐시 권한은 CPU · GPU 노드 역할 둘 다에 인라인 정책 registry-cache로 붙어야 한다."
  }
}
