# EKS 이미지 캐시 (ECR pull-through, GPU-396 · GPU-397)

EKS GPU 노드가 GHCR 비공개 이미지를 NAT로 받으면 NAT 데이터 처리 요금이 나온다(12/08 하루 약 102GiB, $4.59, 대부분 trainer 3.69GB × 노드 30대).
그래서 EKS는 같은 이미지를 **ECR pull-through 캐시**로 받는다. GHCR은 원본 그대로이고 CI, 배포 봇, 온프레는 바뀌지 않는다.

```
EKS 노드 ──(ECR API: NAT, 양이 작음)──────────────▶ ECR 947027666399 us-east-2 ──(처음 한 번)──▶ ghcr.io
         ──(이미지 층: S3 Gateway 엔드포인트, NAT 없음)──▶ S3
```

| 무엇 | 어디 |
|---|---|
| 캐시 규칙 · 시크릿 · 리포지토리 생성 템플릿 | `live/base/registry.tf` (EKS를 내려도 남는다) |
| 설정 (접두어 · 업스트림 · 남길 이미지 수) | `config/prod.yaml` `registry_cache` |
| 노드 권한 `ecr:CreateRepository` (`repository/ghcr/*`만) | `modules/eks/roles.tf` |
| S3 Gateway 엔드포인트 | `modules/vpc/endpoint.tf` (프라이빗 라우팅 테이블 전부) |

EKS에서 쓰는 이미지 주소:

```
947027666399.dkr.ecr.us-east-2.amazonaws.com/ghcr/devoops-team/<이미지>@sha256:...
```

`terraform/run.sh output base -- registry_cache`의 `uri_prefix`가 앞부분이다. 캐시 리포지토리(`ghcr/devoops-team/<이미지>`)는 처음 pull할 때 생기고, 리포지토리마다 최근 5개 이미지만 남는다.

## 처음 설정

1. `terraform/run.sh apply base`
   - 시크릿 `ecr-pullthroughcache/ghcr`가 자리표시 값으로 생기고 캐시 규칙이 그 시크릿을 쓴다. 자리표시 값은 write-only라 state에 남지 않는다.
2. GHCR 토큰을 발급한다 (아래 "토큰").
3. 진짜 값을 넣는다. 토큰은 셸 기록에 남지 않게 파일로 넘긴다.

   ```bash
   umask 077
   read -rs GHCR_TOKEN   # 붙여 넣고 Enter
   printf '{"username":"%s","accessToken":"%s"}' "<GitHub 사용자 이름>" "$GHCR_TOKEN" > /tmp/ghcr-secret.json
   aws secretsmanager put-secret-value --profile devoops --region us-east-2 \
     --secret-id ecr-pullthroughcache/ghcr --secret-string file:///tmp/ghcr-secret.json
   rm -f /tmp/ghcr-secret.json; unset GHCR_TOKEN
   ```

4. 확인한다.

   ```bash
   aws ecr validate-pull-through-cache-rule --profile devoops --region us-east-2 --ecr-repository-prefix ghcr
   # isValid: true 여야 한다
   ```

Terraform은 시크릿 값을 읽거나 되돌리지 않는다. 그래서 값을 바꿔도 plan에 변경이 나오지 않는다.

## 토큰

- GitHub **classic PAT**, 권한은 `read:packages` 하나만 준다. `devoops-team` 패키지를 읽을 수 있는 계정이어야 한다.
- 만료는 **30일**이다.
- 2026-12-09 발급 → 2027-01-08 만료. 프로젝트가 그 전에 끝나서 교체 알림은 두지 않았다(GPU-397).

### 교체

새 PAT를 발급하고 위 "처음 설정"의 3~4번을 다시 한다. 시크릿 ARN이 그대로라 캐시 규칙은 건드리지 않는다. 교체한 뒤에는 아직 캐시되지 않은 이미지를 한 번 받아 실제로 확인한다.

### 만료되면

- 이미 캐시된 이미지는 계속 받아진다.
- **새 trainer · checkpoint 버전을 처음 받을 때 실패한다.** 학습 Pod가 `ImagePullBackOff`에 걸린다.
- 이때는 토큰을 교체하고 Pod를 다시 띄우면 된다.

## base를 올린 뒤 확인

S3 Gateway 엔드포인트가 프라이빗 라우팅 테이블에 붙었는지 본다.

```bash
aws ec2 describe-vpc-endpoints --profile devoops --region us-east-2 \
  --filters Name=service-name,Values=com.amazonaws.us-east-2.s3 \
  --query 'VpcEndpoints[].[VpcEndpointId,VpcEndpointType,State,join(`,`,RouteTableIds)]' --output text
aws ec2 describe-route-tables --profile devoops --region us-east-2 \
  --filters 'Name=tag:Name,Values=*private-rt-*' \
  --query 'RouteTables[].[Tags[?Key==`Name`]|[0].Value,join(`,`,Routes[?GatewayId!=null&&starts_with(GatewayId,`vpce-`)].DestinationPrefixListId)]' --output text
```

- 엔드포인트가 `Gateway`, `available`이고 라우팅 테이블 3개가 붙어 있어야 한다.
- 프라이빗 라우팅 테이블마다 S3 prefix list(`pl-...`) 경로가 있어야 한다.

ECR API(`ecr.api` · `ecr.dkr`) Interface 엔드포인트는 만들지 않는다. API 호출은 NAT를 지나지만 양이 작고, Interface 엔드포인트는 AZ마다 시간 요금이 붙는다.
