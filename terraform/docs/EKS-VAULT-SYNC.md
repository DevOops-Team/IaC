# EKS 재생성 → Vault → VSO 자동 갱신 (GPU-403)

`run.sh apply eks`의 prepare 끝과 start 시작에 자동 실행한다.
Terraform이 선택한 A/B 또는 A/B/C만 처리한다. 존재하지 않는 C를 강제로 조회하지 않는다.

1. Terraform이 EKS, MultiKueue·relocator SA/토큰 및 Argo 등록을 생성한다.
2. Argo의 EKS scheduling 앱이 `training/recovery-worker-stop` SA/Role/Binding을 만든다.
3. 실행기가 종료조회 SA 토큰 Secret을 발급하고, 세 신원의 endpoint·CA·실제 인증·허용/거부 권한을 검사한다.
4. **모든 선택 클러스터의 검증 후** KV 현재 버전을 읽고 CAS로 갱신한다. 동일한 값이면 버전을 늘리지 않는다.
5. VSO Ready와 원본 ↔ Vault ↔ Secret의 키·값 전체 일치, MultiKueue Active를 확인한다.
6. 복컨 Ready Pod 전체에서 실제 `WorkerAPI` 로더의 주소·CA·토큰 해시와 Pod/Workload/JobSet HTTP 조회를 확인한다.
7. prepare는 GPU 0대를 유지한다. 별도 start가 같은 검사를 다시 통과해야 GPU 목표 수량을 적용한다.

관리 Secret 데이터는 VSO만 쓴다. `removed { lifecycle { destroy = false } }`로 기존 Terraform Secret을 삭제하지 않고 state 소유권만 해제한다. Argo 등록 Secret은 계속 Terraform 관리다. 워커의 SA 토큰은 기존과 같이 Terraform state에 포함되므로 원격 state 접근 제한은 유지한다. `vault_worker_credentials` 출력은 sensitive이며 실행기 메모리에서만 사용한다.

## 최초 인계 순서

1. IaC·Gitops 코드를 main에 머지한다. 운영 실행은 사람이 수행한다.
2. **IaC prepare를 먼저 실행**하여 기존 kubeconfig 2종의 Terraform 소유권을 해제한다. VSO 인계 전이라 새 목적지 Secret이 없으면 이번 실행은 동기화 대기에서 멈출 수 있다. 삭제·GPU 증설은 하지 않는다.
3. 관리 master1에서 아래 두 Argo 앱을 수동 Sync한다. 대상 9개 VSS만 `create: true, overwrite: true`로 바뀌며 기존 Secret의 이름·값은 Vault 기준으로 유지된다. VSS가 Secret 수명도 소유하므로 이 VSS들을 임의 삭제/prune하지 않는다.
4. prepare를 다시 실행해 전체 검사를 통과한 후 start를 실행한다. 이후 재생성에서는 수동 KV 등록·Sync·컨트롤러 재시작이 필요 없다. GitOps 정의·SA가 준비되지 않았거나 CA/권한/연결이 잘못되면 제한 시간 뒤 실패하므로 원인을 수정하고 같은 명령을 재실행한다.

현재처럼 관리 Secret이 이미 있으면 첫 prepare에서 새 KV 동기화까지 끝날 수 있다. 최초 인계 이후에는 목적지 Secret이 없어도 VSO가 생성한다.

## vault1: 최초 1회 전용 권한·AppRole 준비

아래 `IAC_DIR`는 main을 받은 IaC 체크아웃이다. Vault 관리자 세션으로 실행한다. 현재 HA CA 파일을 사용하며 TLS 검증을 끄지 않는다. CA 경로가 다르면 실제 새 CA 경로로 변경한다.

```bash
export IAC_DIR="$HOME/IaC"
export VAULT_ADDR="https://172.30.0.82:8200"
export VAULT_TLS_SERVER_NAME="vault.devoops.internal"
export VAULT_CACERT="$HOME/vault-ha-new-ca.crt"
vault status
vault token lookup >/dev/null
vault policy write eks-credentials-sync "$IAC_DIR/scripts/eks/vault-eks-credentials.hcl"

if ! vault auth list -format=json | python3 -c 'import json,sys; sys.exit(0 if "eks-sync/" in json.load(sys.stdin) else 1)'; then
  vault auth enable -path=eks-sync approle
fi
vault write auth/eks-sync/role/eks-credentials-sync \
  token_policies=eks-credentials-sync token_no_default_policy=true \
  token_ttl=30m token_max_ttl=2h secret_id_ttl=720h secret_id_num_uses=0

umask 077
mkdir -p "$HOME/.devoops/vault-eks-sync"
chmod 700 "$HOME/.devoops/vault-eks-sync"
vault read -field=role_id auth/eks-sync/role/eks-credentials-sync/role-id \
  > "$HOME/.devoops/vault-eks-sync/role-id"
vault write -field=secret_id -f auth/eks-sync/role/eks-credentials-sync/secret-id \
  > "$HOME/.devoops/vault-eks-sync/secret-id"
chmod 600 "$HOME/.devoops/vault-eks-sync/role-id" "$HOME/.devoops/vault-eks-sync/secret-id"
```

정책은 자격증명 KV 9개의 data read/create/update와 metadata read만 허용한다. 삭제·다른 KV·Vault 관리 권한은 없다. SecretID는 **30일 만료**이므로 위 SecretID 발급·전송을 월별 교체한다. 만료되면 AWS apply 전에 인증 검사에서 멈춘다. SecretID 원문은 DM/Git/로그에 남기지 않는다. Vault 로그인이 필요한 초기 인증이므로 Vault KV 내부에만 보관하지 않는다.

## master1: 전용 인증 파일과 실행 환경 준비

AWS EKS 관리자 프로파일·Terraform·kubectl·git이 설치된 실행 VM에서 수행한다. Vault VM에서 Terraform을 실행할 필요는 없다. `IAC_DIR`만 실제 IaC 체크아웃 위치로 맞춘다.

```bash
export IAC_DIR="$HOME/IaC"
umask 077
mkdir -p "$HOME/.devoops/vault-eks-sync"
chmod 700 "$HOME/.devoops/vault-eks-sync"
scp vault1@172.30.0.81:.devoops/vault-eks-sync/role-id "$HOME/.devoops/vault-eks-sync/role-id"
scp vault1@172.30.0.81:.devoops/vault-eks-sync/secret-id "$HOME/.devoops/vault-eks-sync/secret-id"
scp vault1@172.30.0.81:vault-ha-new-ca.crt "$HOME/.devoops/vault-eks-sync/ca.crt"
chmod 600 "$HOME/.devoops/vault-eks-sync/role-id" "$HOME/.devoops/vault-eks-sync/secret-id"
python3 -m venv "$HOME/.venvs/devoops-iac"
"$HOME/.venvs/devoops-iac/bin/python" -m pip install PyYAML kubernetes

export PYTHON="$HOME/.venvs/devoops-iac/bin/python"
export ONPREM_KUBECONFIG="$HOME/.kube/config"
export TF_VAR_hub_registration='{"onprem_kubeconfig":"~/.kube/config"}'
export VAULT_ADDR="https://172.30.0.82:8200"
export VAULT_TLS_SERVER_NAME="vault.devoops.internal"
export VAULT_CACERT="$HOME/.devoops/vault-eks-sync/ca.crt"
unset VAULT_TOKEN
kubectl --kubeconfig "$ONPREM_KUBECONFIG" config current-context
aws sts get-caller-identity --profile devoops
cd "$IAC_DIR"
git switch main
git pull --ff-only
bash terraform/run.sh apply eks --gpu-phase prepare
```

`hub_registration` 오브젝트에 팀별 추가 설정이 있으면 기존 tfvars를 유지하고 `onprem_kubeconfig`만 맞춘다. 위 기본값은 master1의 관리 kubeconfig 사용 예시다. AWS SSO가 만료됐으면 `aws sso login --profile devoops`를 먼저 수행한다. 이 환경변수들은 실행 셸마다 다시 설정한다. `~/.bashrc` 등에 비밀값 없이 주소/CA/PYTHON 경로만 보관할 수 있다.

최초 인계 시 두 앱의 수동 Sync(master1):

```bash
for app in gpu-vault-worker-kubeconfigs gpu-vault-recovery-worker-stop; do
  kubectl -n argocd patch application "$app" --type merge \
    -p '{"operation":{"sync":{"prune":false}}}'
done
kubectl -n argocd get applications gpu-vault-worker-kubeconfigs gpu-vault-recovery-worker-stop
bash terraform/run.sh apply eks --gpu-phase prepare
bash terraform/run.sh apply eks --gpu-phase start
```

앱 Sync가 끝난 뒤 prepare를 재실행한다. `start`는 Node Ready/GPU 인식 및 펜싱 해제를 대신하지 않는다. 기존 `on-check --unfence` 절차는 유지한다. 실제 장애 시험·학습 종료·새 복구 제출은 이 검증 과정에서 하지 않는다.

## 실패와 재실행

- `plan`은 Vault 인증·토큰 발급·KV 쓰기·클러스터 변경을 하지 않는다.
- 인증/CA 문제는 AWS apply 전 검사에서 실패한다. CAS 충돌은 새 버전으로 자동 덮어쓰지 않는다.
- 여러 KV는 단일 트랜잭션이 아니다. 중간 실패 시 일부만 갱신될 수 있지만 GPU start는 차단된다. 최신 EKS를 확인하고 재실행하면 같은 값은 건너뛴다.
- 한 EKS 환경의 apply는 한 명이 순차 실행한다. 재생성과 자격증명 교체를 별도 터미널에서 동시에 실행하지 않는다.
- VSO·MultiKueue·복컨 반영 대기는 각 300초, 종료조회 토큰 발급은 60초다. 만료 시 정상으로 간주하지 않는다.
- 복컨은 마운트된 Secret을 실행 중 읽는 이미지가 필요하다. 예전 init 스냅샷 전용 이미지는 최신 이미지 배포 후 재실행한다. 매번 강제 rollout하지 않는다.
- 정상 HTTP 조회는 **연결 검사**다. 특정 옛 학습 전체 종료/OLD_RUN_STOPPED 증거로 기록하지 않는다.
