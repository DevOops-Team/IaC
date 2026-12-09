# ECR pull-through 캐시 (GPU-396 / GPU-397)

EKS GPU 노드가 GHCR 이미지(trainer · checkpoint · dcgm-hostengine)를 NAT로 받으며 생기는 NAT 데이터 처리 요금을 없앤다.
GHCR은 원본으로 그대로 두고(CI · 배포 봇 push, 온프레 pull 변화 없음), EKS만 같은 계정 · 리전 ECR 캐시를 거쳐 받는다.
이미지 층은 S3에서 내려오고 S3 Gateway 엔드포인트가 있어 NAT를 지나지 않는다.

| 무엇 | 어디 | 비고 |
|---|---|---|
| 캐시 규칙 `ghcr` → `ghcr.io` | `live/base/ecr-cache.tf` | EKS를 내려도 남는다 |
| 시크릿 `ecr-pullthroughcache/ghcr` (`username`, `accessToken`) | `live/base/ecr-cache.tf` | **껍데기만 TF**. 값은 아래 절차로 손으로 넣는다 |
| 리포지토리 생성 템플릿 (접두어 `ghcr`, PULL_THROUGH_CACHE) | `live/base/ecr-cache.tf` | MUTABLE 태그, 최근 `ecr_cache.keep_images`개만 남김 |
| GPU 노드 역할 `ecr:CreateRepository` · `ecr:BatchImportUpstreamImage` (`repository/ghcr/*`) | `modules/eks/roles.tf` | PullOnly 관리형 정책에 CreateRepository가 없다 |
| 설정 값 | `config/prod.yaml` `ecr_cache` | |

이미지 주소: `947027666399.dkr.ecr.us-east-2.amazonaws.com/ghcr/devoops-team/<이미지>@<digest>`

## 토큰을 Terraform에 넣지 않는 이유

`aws_secretsmanager_secret_version`을 두지 않는다. 그래서 토큰이 Git과 state에 남지 않고, 값을 바꿔도 plan에 잡히지 않는다.
시크릿 암호화는 기본 키(`aws/secretsmanager`)만 된다(ECR 제약, CMK 불가). 이름은 `ecr-pullthroughcache/`로 시작해야 한다.

## 처음 적용 순서

시크릿에 값이 있어야 캐시가 GHCR에서 받을 수 있다. 시크릿을 먼저 만들고 값을 넣은 뒤 나머지를 올린다.

```sh
# 1) 시크릿 껍데기만 먼저
terraform/run.sh apply base -- -target=aws_secretsmanager_secret.ghcr_pull_through_cache

# 2) 값 넣기 (GHCR classic PAT, 권한 read:packages 하나, 만료 30일). 토큰을 셸 기록에 남기지 않도록 read -s로 받는다
read -r GHCR_USER
read -rs GHCR_TOKEN
aws secretsmanager put-secret-value --profile devoops --region us-east-2 \
  --secret-id ecr-pullthroughcache/ghcr \
  --secret-string "$(jq -n --arg u "$GHCR_USER" --arg t "$GHCR_TOKEN" '{username:$u, accessToken:$t}')"
unset GHCR_TOKEN

# 3) 규칙 · 생성 템플릿 (base 전체)
terraform/run.sh apply base

# 4) 인증 확인
aws ecr validate-pull-through-cache-rule --profile devoops --region us-east-2 --ecr-repository-prefix ghcr
#    → "isValid": true

# 5) 노드 권한: EKS가 켜져 있을 때 eks를 apply하면 GPU 노드 역할에 인라인 정책이 붙는다 (노드 교체 없음)
terraform/run.sh apply eks
```

## 확인 (EKS를 올린 뒤)

```sh
# S3 Gateway 엔드포인트: State available, 유형 Gateway
aws ec2 describe-vpc-endpoints --region us-east-2 --filters Name=service-name,Values=com.amazonaws.us-east-2.s3
# 프라이빗 라우팅 테이블 3개에 S3 prefix list(pl-…) → vpce-… 경로
aws ec2 describe-route-tables --region us-east-2 --filters Name=tag:Name,Values='*private-rt-*'
```

ecr.api · ecr.dkr Interface 엔드포인트는 만들지 않는다. API 호출은 NAT를 지나지만 양이 작다.

완료 조건: EKS 노드에서 `…/ghcr/devoops-team/trainer@<digest>`를 받으면 캐시 리포지토리가 만들어지고 pull이 성공한다.

## 토큰 교체 (30일 만료)

* 현재 토큰: 2026-12-09 발급, **2027-01-08 만료** (GPU-397 댓글). 프로젝트가 그 전에 끝나 교체 알림은 두지 않는다.
* 교체: 새 PAT(read:packages)를 발급 → 위 2)의 `put-secret-value`로 같은 시크릿에 값만 바꾼다 → 4)의 `validate-pull-through-cache-rule` → 새 digest를 한 번 실제로 pull해 확인.
  시크릿 ARN이 그대로라 규칙과 Terraform은 바꿀 필요가 없다.
* 만료되면: 이미 캐시된 이미지는 계속 받아진다. **새 trainer · checkpoint 버전을 처음 받을 때 실패**한다(학습 Pod ImagePullBackOff). 만료 전에 교체한다.
