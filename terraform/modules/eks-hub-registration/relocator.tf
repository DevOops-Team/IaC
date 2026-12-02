# relocator(재배치 실행기) 전용 자격 증명 (GPU-174). 노드 수정 권한을 MultiKueue 토큰과 나눈다.
# relocator는 온프레 kueue-system/<alias>-relocator-kubeconfig가 있으면 이것만 쓴다 (K8s relocator.py
# RELOCATOR_KUBECONFIG_SECRET). 워커에서는 노드 get/list/patch로 cordon·taint를 수행한다.
# GPU-341: straggler로 격리한 노드를 검사하려고 monitoring 네임스페이스에서 검사 Job을 만들고 결과를 읽는다
# (Job get/create, 검사 Pod 종료 코드를 읽는 pods list, 검사 Job 틀 ConfigMap get). 검사 Job 틀은 Monitoring 레포가 둔다.
# GPU-303 / ADR-50: 옛 Pod·JobSet·Workload 종료 조회는 복구 컨트롤러 전용 SA가 담당한다.
# relocator는 RR 종료 증거를 사용하며 AWS IAM·Access Entry 대신 이 SA 토큰으로 인증한다.
# 잡 삭제 · 재제출은 관리 클러스터에서 수행한다.

resource "kubernetes_service_account_v1" "relocator" {
  provider = kubernetes.eks

  metadata {
    name      = "relocator"
    namespace = kubernetes_namespace_v1.this["kueue-system"].metadata[0].name
  }
}

resource "kubernetes_cluster_role_v1" "relocator" {
  provider = kubernetes.eks

  metadata {
    name = "relocator-nodes"
  }
  rule {
    api_groups = [""]
    resources  = ["nodes"]
    verbs      = ["get", "list", "patch"]
  }

  depends_on = [terraform_data.api_ready]
}

resource "kubernetes_cluster_role_binding_v1" "relocator" {
  provider = kubernetes.eks

  metadata {
    name = "relocator-nodes"
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role_v1.relocator.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.relocator.metadata[0].name
    namespace = kubernetes_service_account_v1.relocator.metadata[0].namespace
  }
}

# GPU-341: 격리 노드 검사 Job. 이름이 정해진 검사 Job 틀만 읽고, Job은 만들고 읽기만 한다.
# 끝난 Job은 틀의 ttlSecondsAfterFinished로 지워지므로 delete는 주지 않는다.
resource "kubernetes_role_v1" "relocator_node_check" {
  provider = kubernetes.eks

  metadata {
    name      = "relocator-node-check"
    namespace = kubernetes_namespace_v1.this["monitoring"].metadata[0].name
  }
  rule {
    api_groups = ["batch"]
    resources  = ["jobs"]
    verbs      = ["get", "create"]
  }
  rule {
    api_groups = [""]
    resources  = ["pods"]
    verbs      = ["list"]
  }
  rule {
    api_groups     = [""]
    resources      = ["configmaps"]
    resource_names = ["gpu-check-job-template"]
    verbs          = ["get"]
  }
}

resource "kubernetes_role_binding_v1" "relocator_node_check" {
  provider = kubernetes.eks

  metadata {
    name      = "relocator-node-check"
    namespace = kubernetes_role_v1.relocator_node_check.metadata[0].namespace
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.relocator_node_check.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.relocator.metadata[0].name
    namespace = kubernetes_service_account_v1.relocator.metadata[0].namespace
  }
}

resource "kubernetes_secret_v1" "relocator_token" {
  provider = kubernetes.eks

  metadata {
    name      = "relocator"
    namespace = kubernetes_service_account_v1.relocator.metadata[0].namespace
    annotations = {
      "kubernetes.io/service-account.name" = kubernetes_service_account_v1.relocator.metadata[0].name
    }
  }
  type                           = "kubernetes.io/service-account-token"
  wait_for_service_account_token = true
}

# 온프레: relocator Deployment가 읽는 kubeconfig (relocator 토큰만). EKS를 지우면 함께 지워진다.
resource "kubernetes_secret_v1" "relocator_kubeconfig" {
  provider = kubernetes.onprem

  metadata {
    name      = "${var.alias}-relocator-kubeconfig"
    namespace = "kueue-system"
  }
  data = {
    kubeconfig = yamlencode({
      apiVersion = "v1"
      kind       = "Config"
      clusters = [{
        name    = var.alias
        cluster = { server = var.cluster_endpoint, certificate-authority-data = var.cluster_ca_data }
      }]
      users = [{
        name = "${var.alias}-relocator"
        user = { token = kubernetes_secret_v1.relocator_token.data["token"] }
      }]
      contexts = [{
        name    = var.alias
        context = { cluster = var.alias, user = "${var.alias}-relocator" }
      }]
      current-context = var.alias
    })
  }
}
