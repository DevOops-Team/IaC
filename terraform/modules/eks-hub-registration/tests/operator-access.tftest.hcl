mock_provider "kubernetes" {
  alias = "eks"
}
mock_provider "kubernetes" {
  alias = "onprem"
}

variables {
  alias              = "eks-a"
  cluster_name       = "devoops-prod-eks-a"
  cluster_endpoint   = "https://eks-a.example.invalid"
  cluster_ca_data    = "dGVzdC1jYQ=="
  admin_access_ready = "mock-admin-access"
  api_access_ready   = "mock-api-access"
  gpu_quota          = { training = 4, spare = 1 }
  operator_usernames = {
    DevOopsMonitoringOperator = "arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_DevOopsMonitoringOperator_abcdef/{{SessionName}}"
    DevOopsGpuFaultOperator   = "arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_DevOopsGpuFaultOperator_abcdef/{{SessionName}}"
  }
}

run "recreation_restores_rbac_and_admission_with_identity" {
  command = plan
  assert {
    condition = (
      length(terraform_data.operator_access) == 1 &&
      terraform_data.operator_access[0].triggers_replace[0] == var.cluster_endpoint &&
      terraform_data.operator_access[0].triggers_replace[1] == var.cluster_ca_data &&
      terraform_data.operator_access[0].triggers_replace[2] == var.operator_usernames
    )
    error_message = "새 endpoint/CA/역할 username이면 권한과 admission을 함께 다시 설치해야 한다."
  }
}
