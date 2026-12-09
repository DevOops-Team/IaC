# mock apply: 워커·AWS 접속 없이 노드·검사 Job RBAC와 SA 토큰 계약을 확인한다.
mock_provider "kubernetes" {
  alias = "eks"
  mock_resource "kubernetes_secret_v1" {
    defaults = { data = { token = "test-service-account-token" } }
  }
}
mock_provider "kubernetes" {
  alias = "onprem"
  mock_data "kubernetes_secret_v1" {
    defaults = { data = { ".dockerconfigjson" = "{}" } }
  }
}

variables {
  alias              = "eks-a"
  cluster_endpoint   = "https://eks-a.example.invalid"
  cluster_ca_data    = "dGVzdC1jYQ=="
  admin_access_ready = "mock-admin-access"
  api_access_ready   = "mock-api-access"
  gpu_quota          = { training = 4, spare = 1 }
}

run "preserves_node_access_and_token_auth" {
  command = apply

  assert {
    condition = (
      kubernetes_cluster_role_v1.relocator.metadata[0].name == "relocator-nodes" &&
      length(kubernetes_cluster_role_v1.relocator.rule) == 1 &&
      toset(kubernetes_cluster_role_v1.relocator.rule[0].resources) == toset(["nodes"]) &&
      toset(kubernetes_cluster_role_v1.relocator.rule[0].verbs) == toset(["get", "list", "patch"]) &&
      kubernetes_cluster_role_binding_v1.relocator.role_ref[0].name == "relocator-nodes"
    )
    error_message = "relocator의 워커 권한은 nodes get/list/patch여야 한다."
  }
  assert {
    condition = (
      kubernetes_cluster_role_binding_v1.relocator.subject[0].name == "relocator" &&
      kubernetes_cluster_role_binding_v1.relocator.subject[0].namespace == "kueue-system" &&
      yamldecode(output.vault_credentials.kubeconfigs["eks-a-relocator-kubeconfig"]).users[0].user.token == "test-service-account-token" &&
      !contains(keys(yamldecode(output.vault_credentials.kubeconfigs["eks-a-relocator-kubeconfig"]).users[0].user), "exec")
    )
    error_message = "전용 relocator SA 토큰 kubeconfig를 유지하고 AWS exec 인증을 사용하지 않아야 한다."
  }
}

run "grants_node_check_job_access_in_monitoring_only" {
  command = apply

  assert {
    condition = (
      kubernetes_role_v1.relocator_node_check.metadata[0].namespace == "monitoring" &&
      length(kubernetes_role_v1.relocator_node_check.rule) == 3 &&
      anytrue([for r in kubernetes_role_v1.relocator_node_check.rule :
        toset(r.api_groups) == toset(["batch"]) && toset(r.resources) == toset(["jobs"]) &&
      toset(r.verbs) == toset(["get", "create"])]) &&
      anytrue([for r in kubernetes_role_v1.relocator_node_check.rule :
        toset(r.api_groups) == toset([""]) && toset(r.resources) == toset(["pods"]) &&
      toset(r.verbs) == toset(["list"])]) &&
      anytrue([for r in kubernetes_role_v1.relocator_node_check.rule :
        toset(r.api_groups) == toset([""]) && toset(r.resources) == toset(["configmaps"]) &&
        toset(r.verbs) == toset(["get"]) &&
      toset(coalesce(r.resource_names, [])) == toset(["gpu-check-job-template"])])
    )
    error_message = "relocator의 검사 Job 권한은 monitoring의 jobs get/create, pods list, 검사 Job 틀 ConfigMap get뿐이어야 한다."
  }
  assert {
    condition = (
      kubernetes_role_binding_v1.relocator_node_check.metadata[0].namespace == "monitoring" &&
      kubernetes_role_binding_v1.relocator_node_check.role_ref[0].kind == "Role" &&
      kubernetes_role_binding_v1.relocator_node_check.role_ref[0].name == "relocator-node-check" &&
      kubernetes_role_binding_v1.relocator_node_check.subject[0].name == "relocator" &&
      kubernetes_role_binding_v1.relocator_node_check.subject[0].namespace == "kueue-system"
    )
    error_message = "검사 Job Role은 kueue-system/relocator SA에만 monitoring 네임스페이스로 묶여야 한다."
  }
}
