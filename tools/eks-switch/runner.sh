#!/usr/bin/env bash
# eks-switch Job 실행기 (GPU-414). 관리 클러스터 Pod 안에서 terraform/run.sh를 정해진 순서로 돌린다.
#
#   ACTION=on   base 네트워크 on → EKS prepare(GPU 0) → start(GPU 증설) → GPU 노드 Ready 대기 → 펜싱 해제
#   ACTION=off  펜싱 → EKS 삭제 → base 네트워크 off → 과금 리소스 0 확인
#
# 입력 (웹이 넣는다): ACTION · CLUSTER_COUNT(1~3) · TOPOLOGY(spot | ondemand)
# 환경 (Gitops Job 템플릿):
#   AWS: Roles Anywhere sidecar(aws_signing_helper serve, 127.0.0.1:9911). 키는 이 컨테이너에 없다
#   ONPREM: 이 Pod의 ServiceAccount 토큰으로 관리 클러스터 kubeconfig를 만든다
#   VAULT_ADDR · VAULT_CACERT · VAULT_TLS_SERVER_NAME, VAULT_K8S_ROLE(=eks-runner, mount VAULT_K8S_MOUNT 기본 onprem)
#   PFSENSE_JSON: pfSense VPN 동기화 설정 (기본 /etc/eks-switch/pfsense/vpn.json, 켜기에 필요)
#   CA_DIR: Roles Anywhere CA 공개 인증서 (ca.pem 필수, 그 밖의 *.pem은 추가 anchor 이름=파일 이름)
#   TF_VAR_customer_gateway_ip: 온프레 pfSense 공인 IP (network on에 필요)
#   WORK_DIR: IaC를 복사해 실행할 쓰기 가능한 경로 (기본 $HOME/work, emptyDir)
set -euo pipefail

IAC_DIR="${IAC_DIR:-/opt/devoops/IaC}"
ACTION="${ACTION:-}" CLUSTER_COUNT="${CLUSTER_COUNT:-2}" TOPOLOGY="${TOPOLOGY:-spot}"
NODE_WAIT_SECONDS="${NODE_WAIT_SECONDS:-1200}"

log() { echo "[$(date -u +%FT%TZ)] $*"; }
die() { log "error: $*"; exit 1; }
step() { echo; log "======== $*"; }

case "$ACTION" in on|off) ;; *) die "ACTION은 on 또는 off: '${ACTION}'" ;; esac
case "$CLUSTER_COUNT" in 1|2|3) ;; *) die "CLUSTER_COUNT는 1~3: '${CLUSTER_COUNT}'" ;; esac
case "$TOPOLOGY" in spot|ondemand) ;; *) die "TOPOLOGY는 spot 또는 ondemand: '${TOPOLOGY}'" ;; esac
ALIASES=(a b c); ALIASES=("${ALIASES[@]:0:$CLUSTER_COUNT}")

# 이미지의 IaC(root 소유, 읽기 전용 루트)는 terraform init이 .terraform을 못 만든다 → 쓰기 가능한 곳(emptyDir)에 복사해 쓴다
WORK_DIR="${WORK_DIR:-$HOME/work}"
mkdir -p "$WORK_DIR" && rm -rf "$WORK_DIR/IaC" && cp -R "$IAC_DIR" "$WORK_DIR/IaC" || die "IaC를 ${WORK_DIR}에 복사하지 못함 (쓰기 가능한 emptyDir인지 확인)"
IAC_DIR="$WORK_DIR/IaC"
RUN="$IAC_DIR/terraform/run.sh"
CONFIG="$IAC_DIR/terraform/config/${ENVIRONMENT:-prod}.yaml"

# ---------- 관리 클러스터 kubeconfig (ServiceAccount 토큰) ----------
SA=/var/run/secrets/kubernetes.io/serviceaccount
export ONPREM_KUBECONFIG="$HOME/.kube/onprem.yaml"
mkdir -p "$HOME/.kube"; ( umask 077
cat >"$ONPREM_KUBECONFIG" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: onprem
  cluster: {server: "https://${KUBERNETES_SERVICE_HOST}:${KUBERNETES_SERVICE_PORT}", certificate-authority: "$SA/ca.crt"}
users:
- name: runner
  user: {tokenFile: "$SA/token"}
contexts:
- name: onprem
  context: {cluster: onprem, user: runner}
current-context: onprem
EOF
)

# ---------- AWS (Roles Anywhere sidecar) ----------
# run.sh는 --profile devoops를 쓴다. 키 없는 프로파일이면 SDK가 메타데이터 엔드포인트(sidecar)로 넘어간다
export AWS_CONFIG_FILE="$HOME/.aws/config" AWS_EC2_METADATA_SERVICE_ENDPOINT="${AWS_EC2_METADATA_SERVICE_ENDPOINT:-http://127.0.0.1:9911/}"
mkdir -p "$HOME/.aws"; printf '[profile devoops]\nregion = us-east-2\n' >"$AWS_CONFIG_FILE"
for i in $(seq 1 30); do
  aws sts get-caller-identity --profile devoops --query Arn --output text >/dev/null 2>&1 && break
  [ "$i" -lt 30 ] || die "AWS 자격 증명을 받지 못함 (aws-auth sidecar · 인증서 · 역할 확인)"
  sleep 2
done
log "AWS 호출자: $(aws sts get-caller-identity --profile devoops --query Arn --output text)"

# ---------- Vault (EKS 자격 증명 CAS 동기화, GPU-403) ----------
if [ -n "${VAULT_K8S_ROLE:-}" ] && [ -z "${VAULT_TOKEN:-}" ]; then
  VAULT_TOKEN="$(python3 - <<'EOF'
import http.client, json, os, socket, ssl
from urllib.parse import urlsplit
u = urlsplit(os.environ["VAULT_ADDR"])
ctx = ssl.create_default_context(cafile=os.environ["VAULT_CACERT"])
name = os.environ.get("VAULT_TLS_SERVER_NAME") or u.hostname   # IP로 붙고 인증서 이름은 vault.devoops.internal

class Conn(http.client.HTTPSConnection):
    def connect(self):
        self.sock = ctx.wrap_socket(socket.create_connection((self.host, self.port), self.timeout), server_hostname=name)

jwt = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read().strip()
c = Conn(u.hostname, u.port or 443, timeout=15)
c.request("POST", f"/v1/auth/{os.environ.get('VAULT_K8S_MOUNT', 'onprem')}/login",
          json.dumps({"role": os.environ["VAULT_K8S_ROLE"], "jwt": jwt}), {"Content-Type": "application/json"})
r = c.getresponse(); data = r.read()
if r.status != 200:
    raise SystemExit(f"Vault 로그인 실패 HTTP {r.status}")
print(json.loads(data)["auth"]["client_token"])
EOF
)" || die "Vault Kubernetes 인증 실패 (role ${VAULT_K8S_ROLE})"
  export VAULT_TOKEN
  log "Vault: Kubernetes 인증으로 토큰 받음 (role ${VAULT_K8S_ROLE}, 값 비출력)"
fi

# ---------- base 입력 ----------
CA_DIR="${CA_DIR:-/etc/eks-switch/ca}"
[ -f "$CA_DIR/ca.pem" ] || die "Roles Anywhere CA 공개 인증서가 없음: $CA_DIR/ca.pem"
export CA_CERT="$CA_DIR/ca.pem"
extra="$(for f in "$CA_DIR"/*.pem; do n="$(basename "$f" .pem)"; [ "$n" = ca ] || printf '%s="%s",' "$n" "$f"; done)"
[ -z "$extra" ] || export TF_VAR_additional_ca_certificate_paths="{${extra%,}}"
export TF_VAR_cluster_count="$CLUSTER_COUNT" PYTHON="${PYTHON:-python3}" K8S_REPO="${K8S_REPO:-/opt/devoops/K8s}"
GATE="$K8S_REPO/scheduling/ops/eks_gate.py"

# pfSense VPN 동기화 (base vpn-sync, GPU-270): 네트워크를 켜면 새 VPN 터널 값을 양쪽 pfSense에 SSH로 넣는다.
# JSON 안의 ssh_config · identity_file 경로는 같은 Secret 마운트(/etc/eks-switch/pfsense) 안을 가리켜야 한다
PFSENSE_JSON="${PFSENSE_JSON:-/etc/eks-switch/pfsense/vpn.json}"
if [ -f "$PFSENSE_JSON" ]; then
  export TF_VAR_vpn_sync="{ config_path = \"$PFSENSE_JSON\" }"
elif [ "$ACTION" = on ]; then
  die "pfSense VPN 동기화 설정이 없음: ${PFSENSE_JSON} (없으면 VPN 터널이 pfSense에 반영되지 않아 EKS에 닿지 못함)"
fi

# config의 클러스터당 GPU 수 (학습 + 예비)
GPU_PER_CLUSTER="$(python3 -c 'import sys,yaml; g=yaml.safe_load(open(sys.argv[1]))["eks"]["gpu"]; print(int(g["training"])+int(g["spare"]))' "$CONFIG")"

eks_kubeconfig() { # $1=alias → 파일 경로
  local f="$HOME/.kube/eks-$1.yaml"
  aws eks update-kubeconfig --profile devoops --name "devoops-prod-eks-$1" --alias "eks-$1" --kubeconfig "$f" >/dev/null
  echo "$f"
}

wait_gpu_nodes() { # $1=alias
  local f n deadline=$((SECONDS + NODE_WAIT_SECONDS))
  f="$(eks_kubeconfig "$1")"
  while :; do
    n="$(kubectl --kubeconfig "$f" get nodes -o jsonpath='{range .items[*]}{.status.conditions[?(@.type=="Ready")].status} {.status.allocatable.nvidia\.com/gpu}{"\n"}{end}' 2>/dev/null \
         | awk '$1=="True" && $2>=1' | wc -l | tr -d ' ')"
    log "eks-$1 GPU 노드 Ready ${n}/${GPU_PER_CLUSTER}"
    [ "$n" -ge "$GPU_PER_CLUSTER" ] && return 0
    [ "$SECONDS" -lt "$deadline" ] || die "eks-$1 GPU 노드가 ${NODE_WAIT_SECONDS}초 안에 Ready가 되지 않음 (spot 용량 · 노드그룹 확인)"
    sleep 20
  done
}

log "ACTION=${ACTION} CLUSTER_COUNT=${CLUSTER_COUNT} (${ALIASES[*]}) TOPOLOGY=${TOPOLOGY} GPU/클러스터=${GPU_PER_CLUSTER}"

if [ "$ACTION" = on ]; then
  step "1/5 base 네트워크 켜기 (VPC · NAT · VPN)"
  "$RUN" apply base --network on -y
  step "2/5 EKS prepare (GPU 0대, Vault 동기화 검사)"
  "$RUN" apply eks --topology "$TOPOLOGY" -y
  step "3/5 EKS start (GPU 증설)"
  "$RUN" apply eks --topology "$TOPOLOGY" --gpu-phase start -y
  step "4/5 GPU 노드 Ready 대기"
  for a in "${ALIASES[@]}"; do wait_gpu_nodes "$a"; done
  step "5/5 펜싱 해제 (eks_gate on-check --unfence)"
  for a in "${ALIASES[@]}"; do
    KUBECONFIG="$ONPREM_KUBECONFIG:$(eks_kubeconfig "$a")" "$PYTHON" "$GATE" \
      --manager-context onprem --worker-context "eks-$a" on-check "eks-$a" --unfence
  done
  log "완료: EKS ${ALIASES[*]} 켜짐, 학습 잡을 받을 수 있음"
else
  step "1/3 펜싱 → EKS 삭제"
  "$RUN" destroy eks --topology "$TOPOLOGY" -y
  left="$(aws eks list-clusters --profile devoops --query 'length(clusters)' --output text)"
  [ "$left" = 0 ] || die "EKS 클러스터가 ${left}개 남아 있음 — 네트워크를 지우지 않고 멈춤"
  step "2/3 base 네트워크 끄기"
  "$RUN" apply base --network off -y
  step "3/3 과금 리소스 확인"
  nat="$(aws ec2 describe-nat-gateways --profile devoops --filter Name=state,Values=available,pending,deleting --query 'length(NatGateways)' --output text)"
  vpn="$(aws ec2 describe-vpn-connections --profile devoops --filters Name=state,Values=available,pending,deleting --query 'length(VpnConnections)' --output text)"
  ec2="$(aws ec2 describe-instances --profile devoops --filters Name=instance-state-name,Values=pending,running --query 'length(Reservations[].Instances[])' --output text)"
  log "남은 것: EKS 0 · NAT ${nat} · VPN ${vpn} · EC2 ${ec2}"
  [ "$nat$vpn$ec2" = 000 ] || die "과금 리소스가 남아 있음"
  log "완료: EKS · 네트워크 꺼짐"
fi
