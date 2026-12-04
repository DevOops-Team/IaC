# EKS 관리형 GPU 노드 — 구매 방식과 실행 단계

2026-12-03 GPU-338 기준. Spot과 On-Demand 두 설정이 공통 모듈과 같은 prod/eks state를 사용한다.
기본은 A/B/C 3클러스터, 각 CPU 1대 + GPU 학습 4대·예비 1대다. CPU는 항상 On-Demand다.

| 클러스터 | 워커 AZ | CPU | GPU 학습/예비 | Service CIDR |
| --- | --- | --- | --- | --- |
| A | us-east-2a | t3.large 1 | 4/1 | 10.100.0.0/16 |
| B | us-east-2b | t3.large 1 | 4/1 | 10.101.0.0/16 |
| C | us-east-2c | t3.large 1 | 4/1 | 10.102.0.0/16 |

- 구매 방식은 `--topology spot` / `--topology ondemand`로 선택한다.
  공개 설정 파일은 `live/eks/profiles/spot.tfvars`·`ondemand.tfvars`이며 비밀값을 넣지 않는다.
- 공통 수량은 `config/prod.yaml`의 `eks.cluster_count`(1~3), `eks.gpu.training`·`spare`다.
  `cluster_count` Terraform 변수로도 클러스터 수를 지정할 수 있다.
- GPU 유형은 g4dn.xlarge 하나다. 15대에는 해당 구매 방식의 G·VT quota 60 vCPU가 필요하다.
  Spot과 On-Demand quota는 별도이며 증액 요청 접수와 승인 완료를 구분한다.
- Service CIDR·AZ는 `eks.clusters`에서 관리한다. 제어 영역은 여러 AZ 서브넷을 사용하지만,
  각 클러스터의 CPU·학습·예비 노드는 같은 AZ에 둔다. 기존 VPC·VPN·NAT·Endpoint를 공유한다.
- 기존 test/full 입력은 제거했다. full은 spot으로, test는 spot + cluster_count=2로 옮긴다.
  노드그룹 주소는 유지한다. 실제 state와 다른 수량·구매 방식을 고르면 삭제·교체 계획이 생길 수 있다.

## GPU 과금 시작을 준비 완료 뒤로 미루기

```shell
terraform/run.sh plan eks --topology spot --gpu-phase prepare --proxy
terraform/run.sh apply eks --topology spot --gpu-phase prepare --proxy
# CPU·GitOps 준비, 새 자격증명 발급 및 Vault/VSO 동기화를 마친다.
terraform/run.sh plan eks --topology spot --gpu-phase start --proxy
terraform/run.sh apply eks --topology spot --gpu-phase start --proxy
```

prepare는 신규 GPU 그룹을 min=0/desired=0/max=목표로 만들고 멈춘다. 재실행해도 0대 그룹을
증설하지 않고 실행 중인 그룹을 줄이지 않는다. 설정의 training/spare 자체가 0이면 해당 그룹은 생성하지 않는다.
기반·CPU 비용은 이 단계에서도 발생한다.

start는 현재 EKS 신원, CPU와 시스템 controller, Argo 동기화, MultiKueue 연결,
새 워커 자격증명 3종과 복구 controller 마운트를 읽기 전용으로 검증한 뒤 증설한다.
복구 controller는 종료 중인 Pod를 제외하고 필요한 수의 Ready Pod가 있는지 확인하며,
Ready Pod 전체의 `/etc/recovery/config.json`에 있는 `worker_stop_input.workers`의
실제 `server`를 이번에 증설할 EKS의 AWS 조회 주소와 비교한다. 기본 replicas=3이면 3개 모두 검사한다.
미생성 B/C는 비교 대상에 넣지 않는다. 주소 불일치·설정 누락·JSON 오류·조회 실패는 증설을 막는다.
Vault→VSO→Secret 동기화만으로 initContainer가 만든 설정 파일은 다시 생성되지 않는다.
불일치 시 동기화를 확인한 뒤 운영자가 `recovery-controller`를 롤아웃하고 start 검사를 다시 실행한다.
검사는 자동 재시작이나 Secret 변경을 하지 않는다. 신규 prepare의 GPU 0대는 유지하지만,
이미 실행 중인 GPU를 이 검사 실패 때문에 축소하지는 않는다. 실제 학습·복구 E2E는 별도다.
GPU 없이 완료 가능한 검사만 사전 조건으로 사용한다. 자세한 항목은 [실행 문서](../README.md)를 따른다.
Vault 원본 갱신이나 Secret 덮어쓰기는 이 실행기가 하지 않는다.

start 계획에 GPU 증설 외 변경이 남으면 중단한다. 준비 검사 뒤 최신 plan을 다시 검증하며,
삭제·교체·기존 GPU 축소는 자동 적용하지 않는다. 실행 중 Spot↔On-Demand 전환도 이 제한에 해당한다.
팀 사용 종료·펜싱·종료 순서를 따른 뒤 선택한 구매 방식으로 재생성한다.

## 유지하는 노드 설정

- 기존 NVIDIA AL2023 관리형 AMI·고정 release version·로컬 NVMe RAID0을 유지한다.
- 루트 EBS는 gp3·암호화·종료 시 삭제, IMDSv2 필수다. 학습 데이터·체크포인트는 S3에 둔다.
- 공통 라벨과 GPU taint, 예비의 `devoops/spare=true:NoSchedule`을 유지한다.
  Karpenter·GPU 점유 placeholder는 사용하지 않는다.
- GPU 확보·실제 Ready·회수 중 수량 유지는 별도 문제다. Spot 자동 fallback은 없다.
  규모를 바꾸면 Kueue quota·학습 명세와 일치 여부도 확인해야 한다.

## 검증과 한계

Terraform mock 계획으로 두 구매 방식의 공통 수량·서로 다른 AZ·예비 분리를 확인한다.
모의 CLI로 prepare에서 증설하지 않는지, start 검사 실패·다른 설정 변경 시 apply를 막는지 확인한다.
실제 배포 전환·GPU 재확보·학습 장애복구 E2E는 팀 사용이 끝난 뒤 별도로 검증한다.

공식 근거: [EKS 관리형 노드 그룹](https://docs.aws.amazon.com/eks/latest/userguide/managed-node-groups.html),
[GPU 노드 그룹](https://docs.aws.amazon.com/eks/latest/userguide/ml-node-groups.html).
