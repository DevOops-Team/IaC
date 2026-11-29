# GPU-219: Spot 회수 예고 시험용 FIS 서비스 역할. 노드/Pod에 연결하지 않는다.
# base에 두어 EKS 및 network.enabled와 무관하게 유지한다. 실험 템플릿/실행은 Monitoring 담당.
resource "aws_iam_role" "fis_spot_interruptions" {
  name        = "${local.name_prefix}-fis-spot-interruptions"
  description = "GPU-219: FIS Spot interruption experiments on DevOops GPU nodes"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "fis.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:aws:fis:${local.region}:${local.account_id}:experiment/*" }
      }
    }]
  })
}

resource "aws_iam_role_policy" "fis_spot_interruptions" {
  name = "spot-interruption-experiment"
  role = aws_iam_role.fis_spot_interruptions.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InterruptDevOopsGpuSpotInstances"
        Effect   = "Allow"
        Action   = "ec2:SendSpotInstanceInterruptions"
        Resource = "arn:aws:ec2:${local.region}:${local.account_id}:instance/*"
        Condition = {
          StringEquals = {
            "ec2:ResourceTag/Project"     = local.cfg.project
            "ec2:ResourceTag/Environment" = local.cfg.environment
            "ec2:ResourceTag/EKSCluster"  = [for alias in sort(keys(local.cfg.eks.clusters)) : "${local.name_prefix}-eks-${alias}"]
            "ec2:ResourceTag/NodeRole"    = ["training", "spare"]
            "ec2:InstanceMarketType"      = "spot"
          }
        }
      },
      {
        # DescribeInstances는 리소스 ARN으로 제한할 수 없어 리전 조건을 사용한다.
        Sid       = "DescribeInstancesInExperimentRegion"
        Effect    = "Allow"
        Action    = "ec2:DescribeInstances"
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.region } }
      }
    ]
  })
}
