# 값은 config/<environment>.yaml에서 읽고, 계정 ID는 aws sts로 읽는다.
variable "environment" {
  description = "config/<environment>.yaml을 고른다."
  type        = string
  default     = "prod"
}

variable "network_enabled" {
  description = "config network.enabled를 덮어쓴다. null이면 config 값을 쓴다 (run.sh --network on|off, GPU-414)."
  type        = bool
  default     = null
}

locals {
  cfg             = yamldecode(file("${path.root}/../../config/${var.environment}.yaml"))
  name_prefix     = "${local.cfg.project}-${local.cfg.environment}"
  network_enabled = var.network_enabled == null ? local.cfg.network.enabled : var.network_enabled
}

data "aws_caller_identity" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = local.cfg.region
}
