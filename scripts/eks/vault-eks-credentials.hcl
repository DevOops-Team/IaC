# GPU-403: 선택 가능한 A/B/C 자격증명 9개만. 삭제·다른 KV·관리 권한 없음.
path "devoops/data/onprem/kueue-system/eks-a-kubeconfig" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/kueue-system/eks-a-kubeconfig" {
  capabilities = ["read"]
}
path "devoops/data/onprem/kueue-system/eks-a-relocator-kubeconfig" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/kueue-system/eks-a-relocator-kubeconfig" {
  capabilities = ["read"]
}
path "devoops/data/onprem/platform/recovery-worker-stop-eks-a" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/platform/recovery-worker-stop-eks-a" {
  capabilities = ["read"]
}
path "devoops/data/onprem/kueue-system/eks-b-kubeconfig" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/kueue-system/eks-b-kubeconfig" {
  capabilities = ["read"]
}
path "devoops/data/onprem/kueue-system/eks-b-relocator-kubeconfig" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/kueue-system/eks-b-relocator-kubeconfig" {
  capabilities = ["read"]
}
path "devoops/data/onprem/platform/recovery-worker-stop-eks-b" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/platform/recovery-worker-stop-eks-b" {
  capabilities = ["read"]
}
path "devoops/data/onprem/kueue-system/eks-c-kubeconfig" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/kueue-system/eks-c-kubeconfig" {
  capabilities = ["read"]
}
path "devoops/data/onprem/kueue-system/eks-c-relocator-kubeconfig" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/kueue-system/eks-c-relocator-kubeconfig" {
  capabilities = ["read"]
}
path "devoops/data/onprem/platform/recovery-worker-stop-eks-c" {
  capabilities = ["read", "create", "update"]
}
path "devoops/metadata/onprem/platform/recovery-worker-stop-eks-c" {
  capabilities = ["read"]
}
path "auth/token/lookup-self" {
  capabilities = ["read"]
}
