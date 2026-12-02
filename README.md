# gpu-iac — Kubernetes 실행 기반

이 저장소는 AWS Terraform과 온프레미스 Ansible/Kubespray 설정을 관리합니다.

AWS VPN 재생성 뒤 양쪽 pfSense의 터널·BGP 반영은 base apply에 연결돼 있습니다. 최초 실행 전에 [VPN HA 동기화](terraform/docs/VPN-HA-SYNC.md)의 로컬 SSH 설정을 준비하세요.

```text
gpu-iac/
├─ bootstrap/
│  └─ certs.sh            # Roles Anywhere CA 확인 · 워크로드 인증서 발급 (기본 backend · mimir · loki · tempo, 60일)
├─ terraform/              # AWS (자세한 구조 · config 추가 방법: terraform/README.md)
│  ├─ run.sh              # state → base → eks 순서 실행 (destroy는 eks)
│  ├─ config/prod.yaml    # 사람이 고치는 값 전부 (CIDR · 버킷 규칙 · EKS 토폴로지 · 워크로드)
│  ├─ state/              # Terraform state 버킷
│  ├─ live/base/          # S3 · DynamoDB · Roles Anywhere · FIS 역할 · VPC (영속 + 기반)
│  ├─ live/eks/           # EKS · GPU 노드그룹 · 온프레 허브 등록 (켜고 끔)
│  ├─ modules/            # vpc · s3 · dynamodb · rolesanywhere(role/) · eks(role/) · eks-hub-registration
│  └─ docs/
├─ ansible/
│  ├─ inventory/onprem/   # Kubernetes VM 6대·HA·MAP 설정
│  ├─ playbooks/
│  │  ├─ infra/           # VM 준비·설치 전 검사
│  │  ├─ k8s/             # 관리 API MAP 확인
│  │  ├─ bootstrap/       # Argo CD 최초 설치·Secret·root 등록
│  │  ├─ network/         # 외부 Cloudflare DNS API
│  │  └─ site.yml         # 클러스터 설치 후 bootstrap 실행
│  └─ roles/
└─ scripts/               # pfSense VPN 인바운드 정책 · Windows용 인증서 발급
```

앱 Deployment·Service·RBAC, Traefik·cert-manager values, frontend Ingress·웹 인증서, EKS 큐·MultiKueue 연결 객체는 Gitops 레포(DevOops-Team/Gitops)가 관리합니다. 이 저장소에서 해당 리소스를 반복 적용하지 않습니다.

Cloudflare DNS-only 레코드는 bootstrap이 관리하며, HTTPS는 Gitops의 Traefik·cert-manager가 처리합니다. 공인 IP → pfSense TCP 전달 → Traefik 경로를 먼저 검증합니다. Kubernetes VM·API VIP·CoreDNS·MAP는 Kubespray가 관리합니다. Kueue·JobSet 컨트롤러는 스케줄링 파트 담당입니다.

온프레미스 실행 순서는 [ansible/PROJECT.md](ansible/PROJECT.md)를 확인합니다.

## AWS Terraform

구조와 config에 무엇을 어떻게 추가하는지는 [terraform/README.md](terraform/README.md).

GPU-219 Spot 회수 예고 시험에 필요한 FIS 서비스 역할은 [FIS 역할 인계](terraform/docs/FIS-SPOT.md)를 참고합니다. ARN 출력은 `terraform/run.sh output base -- -raw fis_spot_role_arn`이며, 역할 생성과 실험 실행은 별개입니다.

- 계정 ID · SSO 역할 이름 · 버킷 이름은 코드에 없습니다. 실행할 때 `aws sts`로 계정을 읽고 이름을 계산합니다 (GPU-171).
- AWS 프로파일 **`devoops`** (팀 공통, 셸의 `AWS_PROFILE`은 무시, `--profile`로만 변경). 리전 · 이름 접두어는 `config/prod.yaml`.
- state는 세 개: `prod/bootstrap`(state 버킷) · `prod/base` · `prod/eks`. [Backend 안내](terraform/docs/STATE-BACKEND.md)
- 레포에 두면 안 되는 값(온프레 공인 IP)은 Git 제외 `terraform/live/base/terraform.local.tfvars`.

| 순서 | 무엇 | 만드는 것 | 필요한 것 |
| --- | --- | --- | --- |
| 0 | `bootstrap/certs.sh` | Roles Anywhere 워크로드 인증서 (60일) | 기존 CA (`~/.devoops/rolesanywhere/prod`) |
| 1 | `state` | state 버킷 | — |
| 2 | `base` | 체크포인트 · 모니터링 S3, 펜싱 DynamoDB, Roles Anywhere 역할, VPC · NAT · VPN | CA 공개 인증서, 온프레 공인 IP |
| 3 | `eks` | EKS A/B(/C) · GPU 노드그룹 · 온프레 허브 등록 | base, 온프레 kubeconfig, `--proxy` |

```shell
aws sso login --profile devoops
bootstrap/certs.sh --status                     # 인증서 만료일
terraform/run.sh plan                           # 전체 plan
terraform/run.sh apply eks --proxy              # EKS 켜기 (base 뒤)
terraform/run.sh destroy                        # EKS 끄기 (지우기 전에 펜싱)
terraform/run.sh output base -- workloads       # signing helper용 ARN
```

- `apply` · `destroy`는 대상 계정 ID를 입력해야 진행합니다 (`-y`로 생략).
- `destroy`는 EKS를 지우기 전에 K8s 레포 `scheduling/ops/eks_gate.py fence`로 클러스터마다 펜싱하고 남은 잡을 확인합니다. 워커가 살아 있을 때 펜싱해야 다시 `apply eks`했을 때 디스패처가 펜싱을 스스로 풉니다. 남은 잡이 있거나 펜싱에 실패하면 지우지 않고 멈춥니다. K8s 레포 경로는 `K8S_REPO`(기본: 이 레포 옆 `K8s`), 파이썬은 `PYTHON`(kubernetes 패키지 필요)으로 정하고, 온프레 kubeconfig의 current-context가 관리 클러스터여야 합니다. 온프레에 닿지 않을 때만 `--skip-fence`로 건너뛰며, 그러면 켠 뒤 `eks_gate.py on-check <eks-x> --unfence`로 직접 풀어야 합니다.
- 새 작업은 `develop`에서 `GPU-n-설명` 브랜치 → `develop` → `main` PR (ADR-20).

## EKS GPU 관리형 노드 그룹

GPU는 EKS Managed Node Group으로 관리합니다 (Karpenter 안 씀, ADR-25). **현재 기본값은 full(A/B/C)**이며, 환경/리소스 이름은 계속 prod를 사용합니다.

| 프로필 | 클러스터 | 시스템 CPU (On-Demand) | GPU (모두 Spot) |
| --- | --- | --- | --- |
| test (명시 선택) | A / B | 각각 t3.large 1대 | 각각 학습 4대 + 예비 1대 고정 (총 10대) |
| full (기본) | A / B / C | 각각 t3.large 1대 | 각각 학습 4대 + 예비 1대 고정 (총 15대) |

두 프로필 모두 `g4dn.xlarge`(T4 1장, 4vCPU)만 사용합니다. test는 GPU 10대(40vCPU), full은 GPU 15대(60vCPU)이며 CPU 노드를 포함하면 full 전체 노드는 18대입니다. A/B/C의 노드는 config `eks.clusters.<x>.az_index`의 AZ(us-east-2a/b/c), EKS 제어부는 여러 AZ 서브넷을 사용합니다. 활성 GPU 그룹은 최소=희망=최대 수량으로 고정하므로 Karpenter·Cluster Autoscaler·노드 유지용 자리 표시 Pod를 사용하지 않습니다. Pod 요청만으로 GPU 노드를 추가하지 않습니다.

- 프로필: `config/prod.yaml`의 `eks.topology`(기본 full) 또는 `run.sh --topology test|full`. full→test 전환은 C 삭제를 포함하므로 별도 plan 검토가 필요합니다. 기존 배포 폴더의 설정 복사본이나 `deployment_profile` 명시 값은 자동으로 갱신되지 않으므로 다음 배포에서 확인합니다.
- 인프라 상한/유형/배치와 실행 전 조건: [관리형 GPU 구성·전환 안내](terraform/docs/MANAGED-GPU.md).
- NVIDIA 플러그인 설정은 `terraform/run.sh output eks -- -json gpu_bootstrap`, 클러스터별 endpoint·Pod Identity·GPU 그룹은 `terraform/run.sh output eks -- -json eks_clusters`로 전달합니다. 플러그인 설치와 Kueue·JobSet·큐/RBAC는 쿠버 담당자가 GitOps에서 관리합니다.
- 예비 그룹만 `devoops/spare=true:NoSchedule` taint를 가집니다. NVIDIA 플러그인은 GPU·예비 taint 모두 허용합니다. 일반 학습에는 예비 toleration을 주지 않습니다.
- 비용을 줄일 때는 `terraform/run.sh destroy`로 EKS를 끄고, NAT · VPN까지 끄려면 config `network.enabled: false`로 `apply base`합니다. GPU 할당량(us-east-2 G/VT Spot 60 vCPU, 2026-12-02 확인)과 같은 리전의 다른 사용량은 apply 전에 확인합니다. 할당량은 Spot 공급을 보장하지 않습니다.

## 장애 감지·서비스 복구

ADR-11에 따라 개인 PC에서 `ansible/playbooks/recovery/`, `ansible/scripts/recovery/`를 필요할 때 수동 실행합니다. 전용 VM·상시 복구 timer는 사용하지 않습니다. 기본은 관찰 전용이며 설치/부트스트랩 site.yml과 분리합니다. [RECOVERY.md](ansible/RECOVERY.md)를 확인합니다.

## EKS ↔ 온프레 허브 등록

EKS를 만들고 지울 때 온프레 관리 클러스터 등록(Argo CD 클러스터 Secret, MultiKueue kubeconfig, EKS의 `multikueue-sa` · `argocd-manager` · `training/ghcr-pull`)도 `terraform/eks`가 함께 만들고 지웁니다. 큐 · ApplicationSet은 Gitops가 관리합니다. [허브 등록 안내](terraform/docs/EKS-HUB-REGISTRATION.md).
