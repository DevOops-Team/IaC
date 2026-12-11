# EKS 운영자 접근 자동 등록

GPU-394 · 기존 수동 등록과 같은 권한을 EKS 생성 과정에 포함한다.

## 적용 경로

1. live/eks가 IAM Identity Center의 `DevOopsMonitoringOperator`·`DevOopsGpuFaultOperator` 역할을 이름으로 조회한다. suffix를 하드코딩하지 않고 각 역할이 정확히 하나인지 확인한다.
2. modules/eks가 A/B 및 구성에 포함된 C에 STANDARD access entry를 생성한다. 그룹은 `devoops:observability-readers`다. 관리자 access policy는 추가하지 않는다.
3. EKS API 접근·관리자 권한과 monitoring 네임스페이스 준비 뒤 hub-registration hook이 기존 RBAC 및 admission 객체 7개를 설치한다. 새 endpoint/CA/역할 username 또는 설치 파일 변경 시 다시 실행한다.
4. `run.sh apply eks --gpu-phase prepare`는 기존 수동 entry를 같은 state에 먼저 import한다. plan-only·start에서는 import하지 않는다. state에 이미 있으면 생략하고, 다른 Kubernetes 그룹이 붙은 entry는 덮어쓰지 않고 중단한다.

웹 eks-switch도 같은 run.sh를 호출한다. 새 main 커밋의 실행 이미지 digest로 Job을 갱신해야 웹 실행에 반영된다. PR 머지만으로 이미 실행 중인 이미지가 바뀌지는 않는다.

## 권한 범위

| 대상 | 범위 |
| --- | --- |
| 두 운영자 역할 | 전 네임스페이스 기본 view와 nodes/namespaces get·list·watch. Secret 조회·일반 쓰기 제외 |
| GPU 역할의 solky 세션 | monitoring의 net-block·gpu-clock·xid-test 생성/patch/삭제, 해당 Pod exec/log |
| 같은 GPU 역할의 다른 사용자 | 기존 조회만. 장애 Pod 쓰기 제외 |

Pod create는 RBAC의 resourceNames만으로 제한할 수 없다. VAP/Binding으로 Pod 이름·검토 이미지/명령·capabilities·GPU/hostname selector·기본 SA와 token 비활성·volume 금지·2시간 기한을 유지한다. 모든 객체의 server dry-run 후 admission을 먼저 설치하고 쓰기 RoleBinding은 마지막에 설치한다. 설치 실패는 apply 실패로 전파되며 임의 권한 확장이나 자동 재시도는 하지 않는다.

## 기존 클러스터 인수 및 확인

- 기존 수동 entry 인수는 현재 state의 cluster_names에 있는 A/B/C만 대상으로 한다. raw terraform apply를 직접 사용할 때는 먼저 해당 entry를 import하거나 run.sh prepare를 사용한다. 기존 namespace·워크로드·노드는 변경하지 않는다.
- `terraform state list`의 `module.eks["a"].aws_eks_access_entry.operator["DevOopsMonitoringOperator"]` 등과 실제 `aws eks describe-access-entry`를 비교한다.
- 등록 후 새 운영자 SSO 프로필로 nodes/pods/events 조회 및 Secret 조회 거부를 확인한다. solky의 monitoring 고정 Pod는 server dry-run으로 허용, 다른 이름·이미지·권한·노드 조건은 거부되어야 한다.
- EKS 삭제 시 hook에 별도 destroy 명령은 없다. Kubernetes 객체는 클러스터 삭제로 사라지고 다음 생성에서 다시 설치된다. IAM Permission Set은 유지된다.
- 훅 설치 도구: AWS CLI·kubectl·Python 표준 라이브러리. EKS 인증 토큰은 AWS exec로 받고 임시 kubeconfig는 종료 시 제거한다. kubeconfig/토큰·Secret 값은 출력하지 않는다.

## 검증 범위

12/11 현재 A/B 수동 복구 후 새 SSO 조회24건·사용자/자원별 권한30건·admission dry-run24건을 통과했다. 실제 장애 Pod 생성·장애 주입은 하지 않았다. 자동 경로의 Terraform mock 및 설치/인수 실패 경계 시험은 별도로 수행한다. 실제 삭제→재생성 종단 시험은 팀 기동·종료 일정에 맞춰 확인한다.
