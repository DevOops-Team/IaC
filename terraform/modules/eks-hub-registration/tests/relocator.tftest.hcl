# mock apply: 워커·AWS 접속 없이 노드 RBAC와 SA 토큰 계약을 확인한다.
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
      yamldecode(kubernetes_secret_v1.relocator_kubeconfig.data["kubeconfig"]).users[0].user.token == "test-service-account-token" &&
      !contains(keys(yamldecode(kubernetes_secret_v1.relocator_kubeconfig.data["kubeconfig"]).users[0].user), "exec")
    )
    error_message = "전용 relocator SA 토큰 kubeconfig를 유지하고 AWS exec 인증을 사용하지 않아야 한다."
  }
}
