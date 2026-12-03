# 값은 config/<environment>.yaml에서 읽고, 계정 ID는 aws sts로 읽는다.
variable "environment" {
  description = "config/<environment>.yaml을 고른다."
  type        = string
  default     = "prod"
}

variable "deployment_profile" {
  description = "구매 방식 이름 (spot | ondemand). 비우면 config eks.topology. run.sh --topology가 넘긴다."
  type        = string
  default     = null
  validation {
    condition     = var.deployment_profile == null ? true : contains(["spot", "ondemand"], var.deployment_profile)
    error_message = "구매 방식은 spot 또는 ondemand다. 기존 test/full 지정은 변경해야 한다."
  }
}

locals {
  cfg         = yamldecode(file("${path.root}/../../config/${var.environment}.yaml"))
  name_prefix = "${local.cfg.project}-${local.cfg.environment}"
}

data "aws_caller_identity" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = local.cfg.region
}

variable "cluster_count" {
  description = "클러스터 수 1~3. 비우면 config eks.cluster_count를 사용한다."
  type        = number
  default     = null
  validation {
    condition     = var.cluster_count == null ? true : contains([1, 2, 3], var.cluster_count)
    error_message = "클러스터 수는 1, 2, 3 중 하나여야 한다."
  }
}
