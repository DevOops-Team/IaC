# AWS 자원 없이 FIS 역할의 수명·신뢰 경계·장애 주입 범위를 검증한다.
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "947027666399" }
  }
}

# 인증서 파일/실제 Roles Anywhere를 읽지 않는다. 이번 검증 대상은 FIS 역할이다.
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

run "fis_survives_network_shutdown" {
  command = plan

  assert {
    condition     = length(module.vpc) == 0 && output.network == null && aws_iam_role.fis_spot_interruptions.name == "devoops-prod-fis-spot-interruptions"
    error_message = "VPN/EKS가 꺼진 기본 config에서도 FIS 서비스 역할은 base에 남아야 한다."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.fis_spot_interruptions.assume_role_policy).Statement[0].Principal.Service == "fis.amazonaws.com" &&
      jsondecode(aws_iam_role.fis_spot_interruptions.assume_role_policy).Statement[0].Action == "sts:AssumeRole" &&
      jsondecode(aws_iam_role.fis_spot_interruptions.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "947027666399" &&
      jsondecode(aws_iam_role.fis_spot_interruptions.assume_role_policy).Statement[0].Condition.ArnLike["aws:SourceArn"] == "arn:aws:fis:us-east-2:947027666399:experiment/*"
    )
    error_message = "같은 계정·리전의 FIS 실험만 역할을 맡아야 한다."
  }

  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement) == 2 &&
      jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[0].Action == "ec2:SendSpotInstanceInterruptions" &&
      jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[0].Resource == "arn:aws:ec2:us-east-2:947027666399:instance/*" &&
      jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[0].Condition.StringEquals["ec2:ResourceTag/Project"] == "devoops" &&
      jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[0].Condition.StringEquals["ec2:ResourceTag/Environment"] == "prod" &&
      toset(jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[0].Condition.StringEquals["ec2:ResourceTag/EKSCluster"]) == toset(["devoops-prod-eks-a", "devoops-prod-eks-b", "devoops-prod-eks-c"]) &&
      toset(jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[0].Condition.StringEquals["ec2:ResourceTag/NodeRole"]) == toset(["training", "spare"]) &&
      jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[0].Condition.StringEquals["ec2:InstanceMarketType"] == "spot"
    )
    error_message = "다른 프로젝트·환경·클러스터·CPU/On-Demand 노드에 장애를 주입할 수 없어야 한다."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[1].Action == "ec2:DescribeInstances" &&
      jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[1].Resource == "*" &&
      jsondecode(aws_iam_role_policy.fis_spot_interruptions.policy).Statement[1].Condition.StringEquals["aws:RequestedRegion"] == "us-east-2"
    )
    error_message = "리소스 범위를 지원하지 않는 인스턴스 조회만 별도 statement에서 실험 리전으로 허용한다."
  }
}
