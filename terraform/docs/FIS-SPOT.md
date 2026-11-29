# Spot 회수 예고 시험용 FIS 역할 (GPU-219)

AWS Fault Injection Service(FIS)는 장애를 의도적으로 주입해 대응을 검증하는 서비스다. 이번 역할은 `aws:ec2:send-spot-instance-interruptions` 시험에만 사용한다. `PT2M` 시험은 회수 예고 후 실제 Spot 중단을 수반한다. 역할 생성 자체는 실험을 시작하지 않는다.

## 위치와 수명

- Terraform: `live/base/fis.tf`의 역할 1개와 인라인 정책 1개.
- 이름: `<project>-<environment>-fis-spot-interruptions`.
- `network.enabled=false` 및 EKS 삭제 상태에서도 base에 유지한다.
- 노드 instance profile, Pod Identity, Roles Anywhere, EKS Access Entry에는 연결하지 않는다.
- 계정과 리전은 기존 base의 호출 계정 및 config를 따른다. GPU-219 대상은 `947027666399` / `us-east-2`다.

## 신뢰와 권한

| 항목 | 범위 |
|---|---|
| 신뢰 주체 | `fis.amazonaws.com` / `sts:AssumeRole` |
| 신뢰 조건 | 같은 계정의 `aws:SourceAccount`와 같은 리전·계정의 `experiment/*` Source ARN |
| `ec2:SendSpotInstanceInterruptions` | 같은 계정·리전의 인스턴스. `Project`, `Environment`, `EKSCluster`, `NodeRole` 태그와 Spot 유형 조건을 모두 만족해야 함 |
| 대상 태그 | 기존 GPU launch template이 붙이는 프로젝트/환경, config의 EKS 클러스터 이름, `NodeRole=training` 또는 `spare` |
| `ec2:DescribeInstances` | 리소스 단위 권한을 지원하지 않아 `Resource="*"`, 요청 리전 조건 적용 |

CPU 노드, 다른 프로젝트/환경/클러스터, 태그 누락 대상은 회수 예고 권한을 받지 않는다. 태그로 권한을 제한하므로 태그 변경 권한은 별도 운영 권한으로 관리한다. `TerminateInstances`, `StopInstances`, S3, DynamoDB 및 IAM 변경 권한은 이 역할에 넣지 않는다.

## 적용과 인계

1. ADR-20에 따라 develop PR·CI → main PR·리뷰·사람의 병합을 거친다.
2. 현재 운영 config와 계정을 확인해 base plan을 검토한다. 역할 1개·정책 1개 외의 의도하지 않은 변경이 없는지 확인한 뒤 적용한다. 이 역할만 만들려고 `network.enabled`를 켜거나 EKS를 배포할 필요는 없다.
3. 실제 적용 후 역할 ARN을 조회해 Monitoring 담당자에게 전달한다.

```bash
terraform/run.sh output base -- -raw fis_spot_role_arn
```

기본 설정에서 예상되는 ARN은 `arn:aws:iam::947027666399:role/devoops-prod-fis-spot-interruptions`다. 코드상 예상 ARN과 실제 생성·조회 결과를 구분한다.

실험 템플릿과 실행은 [Monitoring deploy/README.md 「장애 주입 ⑨」](https://github.com/DevOops-Team/Monitoring/blob/main/deploy/README.md)를 따른다. 템플릿의 `roleArn`에 위 출력을 넣고, 대상 GPU 노드의 EC2 ARN을 명시한다. 실험 실행자는 별도의 FIS 작업 권한과 해당 역할의 `iam:PassRole` 권한이 필요하다. 이 실행 역할을 생성하는 것만으로 사람에게 실험 시작 권한이 생기지는 않는다.

역할/정책 생성 확인, 실제 Spot 예고 주입, 모니터링 이벤트 발행 및 복구 성공을 각각 따로 기록한다. GPU-219 전체 완료는 모니터링 시험 결과로 판단한다.

## 근거

- [FIS 실험 역할과 SourceAccount/SourceArn](https://docs.aws.amazon.com/fis/latest/userguide/getting-started-iam-service-role.html)
- [FIS 액션과 필수 권한](https://docs.aws.amazon.com/fis/latest/userguide/fis-actions-reference.html#ec2-actions-reference)
- [EC2 권한·리소스·조건 키](https://docs.aws.amazon.com/service-authorization/latest/reference/list_ec2.html)
