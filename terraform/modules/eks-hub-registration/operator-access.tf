# CREATE Pod는 RBAC resourceNames로 제한할 수 없어 VAP/Binding을 먼저 설치한다.
# kubernetes_manifest는 새 클러스터의 plan 단계에서 API schema를 요구하므로,
# API 준비 이후 실행하는 검증된 kubectl hook으로 기존 7개 객체를 함께 관리한다.
resource "terraform_data" "operator_access" {
  count = length(var.operator_usernames) == 0 ? 0 : 1

  triggers_replace = [
    var.cluster_endpoint,
    var.cluster_ca_data,
    var.operator_usernames,
    filesha256("${path.module}/../../../scripts/eks/install_operator_access.py"),
    filesha256("${path.module}/../../../scripts/eks/operator-access.json"),
  ]

  provisioner "local-exec" {
    command = "\"$${PYTHON:-python3}\" \"${path.module}/../../../scripts/eks/install_operator_access.py\""
    environment = {
      OPERATOR_CLUSTER        = var.cluster_name
      OPERATOR_REGION         = var.aws_region
      OPERATOR_ENDPOINT       = var.cluster_endpoint
      OPERATOR_CA             = var.cluster_ca_data
      OPERATOR_FAULT_USERNAME = replace(var.operator_usernames["DevOopsGpuFaultOperator"], "{{SessionName}}", "solky")
    }
  }

  depends_on = [terraform_data.api_ready, kubernetes_namespace_v1.this]
}
