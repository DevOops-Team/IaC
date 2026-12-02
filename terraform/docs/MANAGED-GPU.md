# EKS 관리형 GPU 노드 — 배포 기본 구성

기준 2026-12-02 사용자 결정(GPU-342). 기본 full은 EKS A/B/C 각각 CPU 1대 + 학습 GPU 4대 + 예비 GPU 1대, 총 CPU 3대·GPU 15대다. 명시 선택하는 test는 기존 A/B GPU 10대 구성을 유지한다. 이 변경은 코드·테스트 기준이며 실제 배포·GPU Ready 확인은 별도다.

## 기본 구성과 테스트 선택

환경 이름은 prod를 유지하며 `deployment_profile`만 선택한다. 기본값은 full이며 작은 규모가 필요하면 `--topology test`를 명시한다. 기존 배포 폴더의 config 복사본이나 tfvars의 `deployment_profile`은 자동 갱신되지 않으므로 다음 배포 시 최신 main과 선택 프로필을 확인한다.

| 프로필 | EKS | 노드 AZ | CPU 온디맨드 | GPU Spot 학습 | GPU Spot 예비 | Service CIDR |
| --- | --- | --- | --- | --- | --- | --- |
| test | eks-a | us-east-2a | t3.large 1 | 4 | 1 | 10.100.0.0/16 |
| test | eks-b | us-east-2b | t3.large 1 | 4 | 1 | 10.101.0.0/16 |
| full | eks-a | us-east-2a | t3.large 1 | 4 | 1 | 10.100.0.0/16 |
| full | eks-b | us-east-2b | t3.large 1 | 4 | 1 | 10.101.0.0/16 |
| full | eks-c | us-east-2c | t3.large 1 | 4 | 1 | 10.102.0.0/16 |

- EKS 제어부의 private subnet은 기존 여러 AZ 유지. 위 AZ는 CPU/GPU 워커 그룹의 배치다. 동일 VPC·기존 VPN/NAT/Gateway Endpoint를 공유한다.
- 클러스터 리소스는 `module.eks["a"]`·`module.eks["b"]`·`module.eks["c"]`로 관리하며 C는 full일 때만 생성한다. 프로필 변경 시 실제 state 기준 plan으로 생성·삭제 대상을 확인한다.
- CPU는 시스템 Pod용이며 Karpenter Pod는 설치하지 않는다. Pod 요청만으로 GPU 노드를 추가하지 않는다.
- GPU를 0대로 설정한 그룹은 생성하지 않는다. 활성 그룹은 min=desired=max. full 목표는 15노드/15GPU지만 Spot 회수·용량 부족·교체 중 실제 정상 노드 수를 항상 보장하지 않는다. ASG의 Spot Capacity Rebalancing도 일시적 수량 변동을 일으킬 수 있다.
- 관리형 그룹 자체가 수량을 유지하므로 노드 유지용 placeholder Pod는 불필요. 예비 taint/복구 작업 toleration은 유지한다. GPU를 쥔 placeholder를 기존처럼 배포하면 GPU 1장을 불필요하게 점유하므로 담당자 overlay에서 제거/비활성화해야 한다.

## GPU 그룹의 설정 위치

`terraform/config/prod.yaml`의 `eks.topologies`(프로필별 수량 · 허용 유형)와 `eks.clusters`(Service CIDR · AZ 순번)에서 정하고, `live/eks/clusters.tf`가 클러스터마다 모듈을 부른다. `modules/eks/nodes-gpu.tf`가 그룹별 IAM·Launch Template·Managed Node Group을 만든다.

- test/full 모두 g4dn.xlarge(4vCPU/16GiB/T4 1장) 하나로 제한한다. full GPU 15대를 60vCPU 한도 안에 맞추기 위해 g4dn.2xlarge(8vCPU)는 후보에서 제거했다. JobSet CPU/RAM 요청량은 g4dn.xlarge의 시스템 예약분을 제외한 가용량에 맞춰야 한다.
- 모두 SPOT. EKS 관리형 그룹/ASG의 할당 전략이 지정 AZ와 유형 범위에서 공급한다. 온디맨드 자동 fallback 없음.
- 기본 NVIDIA AMI: AL2023_x86_64_NVIDIA, EKS1.35, release_version=1.35.9-20261107. us-east-2 AWS public SSM에서 읽기 확인한 값으로 고정. 기존 Karpenter custom AMI ID를 그대로 이식하지 않는다.
- GPU root EBS20GiB(gp3·암호화·노드 종료 시 삭제)는 이전 NodePool 크기 유지. 학습 데이터/체크포인트는 S3. IMDSv2 필수.
- 양쪽 그룹 `devoops/gpu=true`, `devoops/node-role=training|spare`, GPU taint `nvidia.com/gpu=true:NoSchedule`. 예비만 추가 라벨/taint `devoops/spare=true:NoSchedule`.
- EC2 인스턴스 태그: EKSCluster(실제 클러스터명), NodeRole(training/spare), Project, Environment, ManagedBy. Karpenter nodepool 태그는 더 이상 기준이 아님. 복구 담당자의 EC2 조회/종료 필터도 이 태그에 맞춰 별도 검토해야 한다.
- 노드 역할은 AmazonEKSWorkerNodePolicy·AmazonEC2ContainerRegistryPullOnly만. CNI와 trainer의 Pod Identity는 별도 유지. 온프레 DescribeCluster IAM은 a/b/c 세 ARN에만 확장한다. TerminateInstances 등의 추가 권한은 이번 요청으로 임의 부여하지 않는다.
- GPU AMI update는 MINIMAL·maxUnavailable=1로 업데이트 전 증설을 줄인다. 업데이트 중 그룹의 가용 노드가 감소할 수 있다. 고정 목표는 무중단/항상 Ready 5대 보장이 아니다.

## 할당량과 공급

2026-12-02 실제 계정 조회 결과 us-east-2 All G and VT Spot Instance Requests=60 vCPU(`L-3819A6DF`). 모든 GPU는 Spot이며 CPU t3.large 온디맨드는 별도 일반 인스턴스 할당량을 사용한다. 적용 직전 할당량과 사용량을 다시 확인한다.

- test A/B는 각각 학습 4 + 예비 1대, 총 GPU10대=40vCPU를 사용한다.
- 기본 full A/B/C는 각각 학습 4 + 예비 1대, 총 GPU15대=60vCPU로 한도를 전부 사용한다. 리전 전체의 다른 G/VT Spot도 같은 quota를 사용하므로 기존 사용량이 있으면 15대를 모두 띄우지 못할 수 있다. 교체 중 추가 용량 여유도 없다.
- Terraform plan 성공과 quota 증가는 Spot 공급이나 노드 Ready의 증명이 아니다. 이번 구성 변경에서는 quota 변경을 요청하거나 실제 인스턴스를 생성하지 않는다.

## plan 선택 (apply 없음)

```shell
terraform/run.sh validate eks
# 기본 A/B/C, GPU 15대 검토
terraform/run.sh plan eks --proxy
# 작은 규모 A/B, GPU 10대 선택
terraform/run.sh plan eks --topology test --proxy
# full 명시 선택도 같은 기본 규모
terraform/run.sh plan eks --topology full --proxy
```

두 프로필은 **동일 state/동일 prod 리소스 이름**을 사용한다. 서로 독립된 환경을 동시에 만드는 용도가 아니다. test→full은 C 생성을, full→test는 C 삭제를 포함한다. 저장 plan의 적용은 선택한 프로필을 정확히 검토한 뒤 별도 실행한다.

## 검증

`terraform/run.sh validate`, fmt, AWS를 mock한 `terraform test`로 test/full 두 프로필의 수량·Spot·허용유형·AZ·예비 분리·Service CIDR·NVIDIA toleration을 검사한다. mock test는 AWS 리소스를 생성하지 않는다. 실제 GPU Ready·애플리케이션 장애복구 E2E는 배포 후 별도 검증 대상.

공식 근거: [EKS 관리형 노드 그룹](https://docs.aws.amazon.com/eks/latest/userguide/managed-node-groups.html), [GPU 노드 그룹](https://docs.aws.amazon.com/eks/latest/userguide/ml-node-groups.html), [업데이트 동작](https://docs.aws.amazon.com/eks/latest/userguide/managed-node-update-behavior.html).
