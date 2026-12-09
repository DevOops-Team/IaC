output "onprem_secrets" {
  description = "이 EKS를 등록한 온프레 Secret 이름 (비밀값 없음)."
  value = {
    multikueue_kubeconfig = "kueue-system/${var.alias}-kubeconfig"
    argocd_cluster        = "${kubernetes_secret_v1.argocd_cluster.metadata[0].namespace}/${kubernetes_secret_v1.argocd_cluster.metadata[0].name}"
    relocator_kubeconfig  = "kueue-system/${var.alias}-relocator-kubeconfig"
  }
}

output "argocd_cluster_labels" {
  value = kubernetes_secret_v1.argocd_cluster.metadata[0].labels
}

output "eks_service_accounts" {
  value = {
    multikueue     = "${kubernetes_service_account_v1.multikueue.metadata[0].namespace}/${kubernetes_service_account_v1.multikueue.metadata[0].name}"
    argocd_manager = "${kubernetes_service_account_v1.argocd_manager.metadata[0].namespace}/${kubernetes_service_account_v1.argocd_manager.metadata[0].name}"
    relocator      = "${kubernetes_service_account_v1.relocator.metadata[0].namespace}/${kubernetes_service_account_v1.relocator.metadata[0].name}"
  }
}

# SA 토큰은 기존부터 Terraform state에 있다. 콘솔에 출력하거나 별도 파일로 내보내지 않는다.
output "vault_credentials" {
  sensitive = true
  value = {
    server  = var.cluster_endpoint
    ca_data = var.cluster_ca_data
    kubeconfigs = {
      "${var.alias}-kubeconfig"           = local.multikueue_kubeconfig
      "${var.alias}-relocator-kubeconfig" = local.relocator_kubeconfig
    }
  }
}
