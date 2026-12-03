# terraform

AWS 인프라. **값은 `config/prod.yaml` 한 곳에서 고치고**, 코드는 리소스 종류별 모듈로 나뉘어 있다.
계정 ID · 프로파일은 코드에 없다. 실행은 `run.sh`로 한다 (GPU-171).

```text
terraform/
├─ run.sh                    state → base → eks 순서 실행 (프로파일 devoops, 계정 ID는 aws sts로)
├─ config/prod.yaml          사람이 고치는 값 전부
├─ state/                    ① Terraform state 버킷 (계정마다 한 번)
├─ live/                     실행 단위 (state 파일 하나씩)
│  ├─ base/                  ② 영속 + 기반: S3 · DynamoDB · Roles Anywhere · VPC   state 키 prod/base
│  │  ├─ storage.tf             module checkpoint · monitoring (s3), fencing · recovery (dynamodb)
│  │  ├─ onprem-roles.tf        온프레 워크로드별 AWS 권한 → module rolesanywhere
│  │  └─ network.tf             module vpc (config network.enabled)
│  └─ eks/                   ③ 켜고 끄는 것: EKS · GPU 노드그룹 · 온프레 허브 등록   state 키 prod/eks
│     ├─ clusters.tf            config 토폴로지의 클러스터마다 module eks
│     └─ hub.tf                 module eks-hub-registration (Argo CD · MultiKueue 등록)
├─ modules/                  리소스 종류별 (각 모듈 안은 리소스 하나 = 파일 하나)
│  ├─ vpc/                   vpc · subnet · igw · nat · route · endpoint · vpn
│  ├─ s3/                    bucket · policy · lifecycle
│  ├─ dynamodb/              table
│  ├─ rolesanywhere/         trust-anchor · roles  └─ role/  워크로드 IAM 역할 + profile + 정책
│  ├─ eks/                   cluster · nodes-cpu · nodes-gpu · addons · access · pod-identity · roles
│  │                         └─ role/  서비스 IAM 역할 (클러스터 · 노드 · CNI · trainer)
│  └─ eks-hub-registration/  EKS 안 SA · 토큰, 온프레 Argo CD · MultiKueue Secret
└─ docs/                     설계 · 운영 문서
```

Terraform은 하위 폴더의 `.tf`를 자동으로 읽지 않는다. `role/`은 부모 모듈이 `module "..." { source = "./role" }`로
부르는 하위 모듈이다.

## 실행

```shell
aws sso login --profile devoops
terraform/run.sh plan                          # state → base → eks
terraform/run.sh apply base                    # S3 · DynamoDB · Roles Anywhere · VPC
terraform/run.sh apply eks --proxy             # EKS (base 뒤, SOCKS 프록시 · 온프레 kubeconfig 필요)
terraform/run.sh apply eks --topology full --proxy
terraform/run.sh destroy                       # eks만 지운다 (지우기 전에 eks_gate fence로 펜싱)
terraform/run.sh output base -- workloads      # signing helper용 ARN
terraform/run.sh validate                      # 자격 증명 없이 문법 (CI와 같음)
```

| 필요한 것 | 어디서 |
| --- | --- |
| CA 공개 인증서 (base) | `~/.devoops/rolesanywhere/prod/ca.pem` 또는 `CA_CERT=` (`bootstrap/certs.sh`) |
| 온프레 공인 IP (base, network.enabled) | `live/base/terraform.local.tfvars`의 `customer_gateway_ip` (Git 제외) |
| 온프레 kubeconfig (eks) | `~/.kube/devoops-onprem.yaml` 또는 `ONPREM_KUBECONFIG=` |
| SOCKS 프록시 (eks) | `--proxy` (ssh -D 1080 k8s-master1) |
| destroy 전 펜싱 (eks) | K8s 레포 `scheduling/ops/eks_gate.py` (`K8S_REPO=`, 기본은 이 레포 옆 `K8s`), kubernetes 패키지가 있는 `PYTHON=`, 온프레 kubeconfig current-context = 관리 클러스터. 못 쓸 때만 `--skip-fence` |

### EKS GPU 단계별 생성 (GPU-347)

`terraform/run.sh apply eks --proxy`는 목표 plan에서 **새로 생성할 GPU 그룹만** 골라
`min=0 / desired=0 / max=목표`로 생성하고 AWS에서 `ACTIVE`를 확인한 뒤,
정상 설정의 `min=desired=max`(학습 4·예비 1)로 증설한다. CPU·AZ·GPU 유형과 토폴로지는 그대로다.
`plan eks`는 최종 목표를 보여 주며, apply는 초기 생성 plan과 증설 plan을 별도로 출력·검사한다.
`-y`가 아니면 각 저장 plan의 적용을 확인받는다.

- 재실행은 최신 plan에서 신규 그룹만 선택한다. 이미 존재하는 그룹은 0대로 내리지 않는다.
  초기 생성 후 중단됐다면 다음 실행은 기존 0대 그룹의 목표 수량 적용으로 이어진다.
- `CREATE_FAILED`의 tainted 그룹 등 삭제·교체가 들어간 plan과 기존 GPU 축소는 자동 적용하지 않는다.
  살아 있는 노드·작업을 먼저 확인하고 별도 펜싱·복구 절차로 처리한다.
- `gpu_bootstrap_groups`/`gpu_bootstrap_roles`는 내부 단계 제어용이다. tfvars나 수동 apply에서 지정하지 않는다.
  **직접 Terraform apply는 이 보호 절차를 거치지 않으므로 운영은 run.sh를 사용한다.**
- EKS apply의 추가 인자는 변수·변수 파일, `-parallelism`, `-lock-timeout`, 출력 옵션만 허용한다.
  저장 plan 위치 인자·`-target`·`-replace`·`-destroy`·refresh/lock 우회는 거부한다.
- 저장 plan에는 비밀값이 들어갈 수 있어 권한을 제한한 임시 디렉터리에 두고 실행 종료 시 제거한다.
  AWS 상태 조회는 Kubernetes용 SOCKS 환경 변수를 제거하고 지정 프로파일·리전을 사용한다.
- 그룹 생성 실패를 용량 대기와 분리하는 개선이며 **Spot 확보 속도나 15대 유지를 보장하지 않는다.**
  증설 완료 뒤에도 Node Ready·GPU 인식·Vault 자격 갱신·`eks_gate on-check` 확인이 필요하다.
  자동 재생성·자동 펜싱 해제·시간 초과 시 GPU 자동 삭제는 하지 않는다.

### EKS 종료 순서 (GPU-336)

`destroy eks`는 **펜싱·OFF 확인 → Argo 재생성 중지 → visibility APIService 정리 → Terraform destroy** 순서로 실행한다.
노드가 먼저 사라지면 `v1beta2.visibility.kueue.x-k8s.io`의 backend도 없어져 namespace discovery가 실패할 수 있다.
각 EKS에 AWS CLI로 임시 kubeconfig를 만들고 해당 APIService만 제거한다. AWS API·토큰 발급은 SOCKS 없이,
kubectl의 EKS 요청은 kubeconfig `proxy-url`로 전달한다. 임시 kubeconfig는 종료 시 삭제한다.

Argo `selfHeal`이 APIService를 다시 만들지 않도록 `argocd/cluster-eks-<별칭>`의
`devoops.site/gpu-worker` 라벨을 먼저 내리고 생성된 scheduling·monitoring Application이 사라지기를 기다린다.
ApplicationSet의 `preserveResourcesOnDeletion: true`, Application의 소유자·목적지와 finalizer 부재를 확인한다.
따라서 이 단계는 원격 워크로드를 prune하지 않는다. 네임스페이스 finalizer 강제 제거도 하지 않는다.

이미 삭제된 AWS 클러스터(`ResourceNotFoundException`), 없는 APIService, 비어 있는 state는 통과한다.
인증·권한 오류, API 접속 실패, 예상과 다른 APIService·Argo 소유 관계는 **destroy 시작 전 중단**한다.
`--skip-fence`도 이 준비는 건너뛰지 않는다. 모든 대상의 사전 검증을 먼저 마친 뒤 등록 라벨을 변경한다.

준비 도중 실패하거나 종료를 취소하면 펜싱과 이미 내린 Argo 등록 라벨은 남는다. 예를 들어 A의 등록 복원은
`kubectl --kubeconfig "$ONPREM_KUBECONFIG" -n argocd label secret cluster-eks-a devoops.site/gpu-worker=true`로 한다.
펜싱은 워커 준비 상태를 확인한 뒤 `eks_gate.py on-check ... --unfence`로 해제한다.
직접 `terraform destroy`를 실행하면 이 준비를 거치지 않으므로 운영 종료에는 `run.sh`를 사용한다.

`depends_on`만으로 삭제 순서를 바꾸어도 Argo가 APIService를 다시 만드는 문제를 해결하지 못한다.
이번 변경은 재생성 주체를 먼저 멈추고 discovery 등록을 제거하여 기존 Terraform 삭제 그래프를 유지한다.
실제 EKS 전체 종료 재검증은 다음 종료 때 수행한다. 모의 CLI 시험은 실제 `run.sh`의 호출 순서와 오류 중단을 검증한다.

복구 컨트롤러 전용 DynamoDB 테이블은 base에서 기존 펜싱 테이블과 별도로 관리한다.
`terraform/run.sh plan base`로 변경을 검토한 다음 `terraform/run.sh apply base`로 생성한다.
`terraform/run.sh output base -- recovery_table`에서 이름과 ARN을 확인하고, 이름을 복구 컨트롤러의
`recovery_table` 설정에 전달한다. 이미 같은 이름의 테이블이 있으면 먼저 Terraform state로 인계한다.

## config에 추가하는 방법 (`config/prod.yaml`)

| 하고 싶은 것 | 고칠 곳 | 실행 |
| --- | --- | --- |
| 네트워크 끄기 · 켜기 (NAT · VPN 과금) | `network.enabled` (끄기 전에 `destroy eks`) | `apply base` |
| 서브넷 · CIDR 바꾸기 | `network.cidr` · `network.subnets` | `apply base` (교체 · 재생성 주의) |
| EKS 규모 바꾸기 | `eks.topology` 또는 `--topology`, 수량은 `eks.topologies.<이름>.gpu` | `apply eks` |
| EKS 클러스터 하나 더 (`d`) | `eks.clusters.d` + 토폴로지의 `clusters` · `gpu`. `live/eks/hub.tf`에 provider · `hub_eks_d` 한 쌍 추가 (provider는 for_each 불가) | `apply eks` |
| 버킷 수명 주기 규칙 | `storage.<버킷>.lifecycle_rules` | `apply base` |
| 버킷 하나 더 | `storage`에 항목 + `live/base/storage.tf`에 `module "<이름>" { source = "../../modules/s3" ... }` | `apply base` |
| 온프레 워크로드 하나 더 | `onprem_workloads`에 이름 + `live/base/onprem-roles.tf`에 정책, 인증서 `bootstrap/certs.sh <이름>` | `apply base` |

## 비용 알림 (GPU-158)

매일 한국 시간 오전 9시 Slack 비용 요약은 별도 `live/cost` root로 관리한다.
기존 `run.sh`의 기본 실행·EKS 종료 대상에는 포함하지 않는다.
[구성·비밀 입력·배포·검증](docs/DAILY-COST-SLACK.md)을 따른다.

## 영속 자원 보호

S3 버킷 · DynamoDB 테이블 · Roles Anywhere trust anchor에는 `prevent_destroy`가 있어 `destroy base`는 실패한다.
비용이 드는 것(EKS, NAT · VPN)은 `destroy eks`와 `network.enabled: false`로 끈다.

## 2026-11-16 구조 변경 (GPU-171)

예전 root `data` · `identity`의 자원(S3 13개 + Roles Anywhere 25개)은 11/16 `import` 블록으로 `live/base`가 넘겨받았다 (import 38 · 변경 0, 이후 imports.tf 삭제)
(plan: 38 import, 0 change). 넘겨받은 뒤 순서는 [docs/STATE-BACKEND.md](docs/STATE-BACKEND.md) "예전 state 정리".
