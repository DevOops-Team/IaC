# eks-switch — 내부망 EKS 켜기 · 끄기 (GPU-414)

관리 클러스터에서 도는 작은 웹이다. 버튼을 누르면 `infra-runner` 네임스페이스에 Job을 하나 만들고,
Job이 `runner.sh`로 `terraform/run.sh`를 정해진 순서로 실행한다. 노트북에서 SSO · SOCKS 터널 · venv를
준비해 run.sh를 돌리던 일을 대신한다.

```
eks-switch (Deployment 1개, Ingress 없음 — Tailscale · 내부 IP만)
  └─ 버튼 → Job eks-<on|off>-<시각> (동시 1개)
       ├─ aws-auth (sidecar): Roles Anywhere → 127.0.0.1:9911 임시 키
       └─ runner: runner.sh → terraform/run.sh
```

| 버튼 | 순서 |
|---|---|
| 켜기 | `apply base --network on` → `apply eks` prepare(GPU 0, Vault 동기화 검사) → `--gpu-phase start` → GPU 노드 Ready 대기 → `eks_gate on-check --unfence` |
| 끄기 | `destroy eks`(펜싱 먼저, 학습 중인 잡이 있으면 멈춤) → EKS 0개 확인 → `apply base --network off` → NAT · VPN · EC2 0개 확인 |

입력은 클러스터 수(1~3)와 구매 방식(spot · ondemand)뿐이다. 그 밖의 run.sh 인자는 넘기지 않는다.

## 안전장치

- 실행 중인 Job이 있으면 버튼이 잠긴다. 동시에 눌러도 Terraform state lock이 한 번 더 막는다.
- Job은 `backoffLimit: 0`. Terraform이 중간에 실패하면 자동으로 다시 돌지 않는다. 로그를 보고 다시 누른다
  (run.sh는 같은 명령을 다시 돌려도 이어서 진행한다).
- 끄기는 EKS가 남아 있으면 네트워크를 지우지 않는다.
- 웹 Pod에는 AWS · Vault 자격 증명이 없다. Job 생성 · 조회 · 로그, MultiKueueCluster 조회 권한만 있다.
- POST는 같은 출처(Origin · Referer의 host = Host)만 받는다.
- 이미지 하나에 웹과 실행기, 빌드한 커밋의 IaC가 들어 있다. 웹과 Job이 같은 digest를 쓰면 같은 IaC로 실행된다.
  K8s 레포(eks_gate.py)는 Dockerfile `K8S_REF` 커밋으로 고정한다.

## Job 템플릿에 필요한 것 (Gitops)

| 항목 | 값 |
|---|---|
| ServiceAccount | `infra-runner/eks-runner`. 관리 클러스터 허브 등록 · 펜싱 · Vault 동기화 검사를 하므로 cluster-admin 수준 |
| aws-auth sidecar | `aws-signing-helper serve` (Backend와 같은 방식). 인증서 CN `devoops-prod-infra-runner` |
| AWS 역할 | `devoops-prod-onprem-infra-runner` (IaC base `onprem-roles.tf`): 관리형 ReadOnlyAccess + 네트워크 · EKS · `devoops-prod-eks-*` 역할 · state 쓰기. 각 EKS에는 이 역할의 클러스터 관리자 접근 항목이 생긴다 |
| Vault 로그인 | Kubernetes 인증 mount `onprem`, role `eks-runner` → 기존 정책 `eks-credentials-sync` (토큰 1시간, 최대 2시간). ansible `vault-kubernetes-auth`의 `vault_existing_policy_roles` |
| Vault → Secret (VSO) | `devoops/onprem/infra-runner/eks-runner-aws-identity` (client.pem · client.key · trust_anchor_arn · profile_arn · role_arn · ca.pem · v2.pem · customer_gateway_ip), `devoops/onprem/infra-runner/eks-runner-pfsense` (vpn.json · ssh_config · identity 키). 공개 레포에 계정 ID · 공인 IP를 두지 않으려고 모두 Vault에서 받는다 |
| 환경 | `VAULT_ADDR=https://vault.devoops.internal:8200` · `VAULT_CACERT`(Secret `vault-vm-ca`) · `VAULT_TLS_SERVER_NAME` · `VAULT_K8S_ROLE=eks-runner` · `TF_VAR_customer_gateway_ip`(Secret) |
| CA | Secret → `/etc/eks-switch/ca/ca.pem`(primary = legacy CA), `v2.pem`(추가 anchor v2 = prod CA). 파일 이름이 anchor 이름이다 |
| pfSense | Secret → `/etc/eks-switch/pfsense/vpn.json`. JSON 안의 `ssh_config` · `identity_file`은 같은 마운트 안 경로 |
| `HOME` · `TF_PLUGIN_CACHE_DIR` | emptyDir (이미지 루트는 읽기 전용). runner.sh가 이미지의 IaC를 `$HOME/work/IaC`(`WORK_DIR`)로 복사해 실행한다 (terraform init이 `.terraform`을 써야 함) |

웹 Deployment 환경 변수: `NAMESPACE`(기본 infra-runner) · `JOB_TEMPLATE`(기본 /etc/eks-switch/job.yaml) ·
`RUNNER_IMAGE`(비우면 템플릿 그대로) · `LISTEN`(기본 0.0.0.0:8080).

## 로컬 시험

```bash
python -m pip install -r tools/eks-switch/requirements.txt
python -m unittest discover -s tools/eks-switch/tests -v
docker build --platform linux/amd64 -f tools/eks-switch/Dockerfile -t eks-switch:local .
```
