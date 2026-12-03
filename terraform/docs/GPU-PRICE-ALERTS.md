# GPU 인스턴스 가격 비교 알림 (GPU-338)

## 목적·비교 범위

평일 월~금 **09:00·12:00·15:00 Asia/Seoul**에 `#aws-비용트래킹`으로 알린다.
EventBridge Scheduler는 해당 분 안에 호출하므로 초 단위 정시 도착을 보장하지 않는다.
EKS가 꺼져 있어도 동작하고, PC 로그인·VPN에 의존하지 않는다.

- `g4dn.xlarge` Linux Shared의 공개 USD 온디맨드 시간당 가격과 AZ별 Spot 가격을 비교한다.
- `config/prod.yaml`의 **full** 토폴로지로 A/B/C 각 5대, 서로 다른 AZ, 총 15대 비용을 합산한다.
- 추천은 전체 Spot 또는 전체 온디맨드 한 가지다. 혼합·자동 배포·기존 노드 교체는 하지 않는다.
- EBS·EKS·네트워크·세금·크레딧·약정 할인은 계산하지 않는다. 인스턴스 가격 비교 전용이다.
- 온디맨드는 Price List `GetProducts`(us-east-1 endpoint, 대상 regionCode는 us-east-2),
  Spot은 EC2 `DescribeSpotPriceHistory`로 조회한다. Cost Explorer·CUR 조회가 아니다.
- Spot은 모든 페이지에서 조회 시각 이하 최신 값을 AZ별로 고른다. API가 시작 시각 직전 가격도 반환하므로
  가격 변경이 오래 없었다는 이유로 현재 유효 단가를 오래된 데이터로 버리지 않는다.
  이 유효시각은 가격 선택에 사용한다. Slack은 아래 요약만 표시한다.

```text
GPU 15대·3시간 기준 현재 가격 비교는:

• Spot: $<3시간 Spot 합계>
• 온디맨드: $<3시간 온디맨드 합계>
• 할인율 <할인율>% → 전체 <구매 방식> 추천
```

## 30%의 근거와 한계

사용자와 합의한 초기 운영 가정은 **유효 테스트 3시간 + 추가 손실 1시간**이다.
추가 손실은 확보 대기·회수 후 복구·재학습 등을 단순화한 값이며 실측 평균이 아니다.

```text
O = 온디맨드 15대 시간당 합계
S = AZ별 Spot 단가 × 각 AZ 노드 수의 합계
T = 유효 테스트 시간 3시간
W = Spot 추가 손실 가정 1시간

온디맨드 예상 = O × T
Spot 예상 = S × (T + W)
손익분기 할인율 = W / (T + W) = 25%
초기 추천 기준 = 손익분기 25% + 운영 여유 5%p = 30%
전체 할인율 = 1 - S / O
전체 할인율 >= 30%이면 Spot, 미만이면 온디맨드 추천
```

추가 시간에도 전체 15대가 과금된다는 가정이다. 실제 대기에는 일부 노드만 과금되므로
실제 비용은 인스턴스별 실행 시간·가격을 적분해야 한다. 알림은 조회 가격이 유지된다는 추정이다.
사용자 요청에 따라 알림은 3시간 양쪽 예상액·할인율·전체 구매 방식 추천만 보낸다.
추가 손실 1시간과 30% 기준은 계산에 유지하며, 상세 근거는 이 문서에서 확인한다.
테스트 일정의 가치는 금액으로 환산하지 않았다. 실제 대기·회수·재학습 기록을 모은 뒤 기준을 조정한다.

가격은 재고·확보 시간·유지를 보장하지 않는다. 온디맨드도 할당량 및 용량 확인이 필요하다.
2026-12-03 조회 시 온디맨드 G·VT 할당량은 8 vCPU였으며 전체 15대는 60 vCPU 승인 후 가능하다.
Spot 회수 시험 자체가 목적이면 가격 추천과 별개로 Spot을 선택해야 한다.

## 보안·실패 처리

- 기존 SSM SecureString `/devoops/prod/cost/slack-webhook`을 읽는다. Terraform/state/Git에 URL을 넣지 않는다.
- 가격 Lambda는 가격 조회·정확한 SSM 파라미터 읽기·자신의 로그 쓰기만 허용한다.
  EC2 생성·종료, EKS 변경·학습 데이터 조회 권한이 없다. VPC에 연결하지 않아 NAT가 필요 없다.
- API 오류·필수 AZ 누락·온디맨드 단가 모호함·0/비정상 가격은 `조회 실패 / 추천 보류`로 알린다.
  실패를 0원 또는 특정 구매 방식으로 간주하지 않는다. 오류 원문이나 Webhook은 알리지 않는다.
- 스케줄러와 비동기 Lambda 자동 재시도는 0으로 두어 오래된 가격 알림의 중복을 줄인다.
  CloudWatch 로그는 14일 보관한다. Lambda·Scheduler·로그 등의 실행 비용 자체는 별도다.

## 배포·검증

별도 `live/cost` 스택으로 관리하며 EKS 종료와 독립적이다. 기존 CUR·일일 비용 알림은 유지한다.
`gpu_price_schedule_enabled`는 기본 false이고, 기존 `schedule_enabled`와 독립적이다.

1. main 코드에서 cost 스택의 기존 backend와 로컬 변수 파일을 그대로 사용한다.
2. 기존 `schedule_enabled=true`를 유지하고 새 `gpu_price_schedule_enabled=false`로 plan한다.
   기존 자원 수정·삭제가 없는지 검토한 뒤 새 가격 알림 자원만 배포한다.
3. `devoops-prod-gpu-prices` Lambda에 `{"dry_run":true}`를 동기 호출한다.
   AZ 3개·각5대·15대 합계·기준30%·추천·단가를 확인한다. 이 호출은 Slack에 보내지 않는다.
4. `{"source":"operator-validation"}`으로 한 번 호출해 실제 Slack 전송을 확인한다.
5. `gpu_price_schedule_enabled=true`로 plan하고 가격 알림 스케줄 1개만 ENABLED로 바뀌는지 확인 후 적용한다.
6. 등록된 cron·시간대·ENABLED, 다음 평일 알림과 기존 매일09시 일일 보고의 유지 상태를 확인한다.

중지하려면 새 변수만 false로 적용한다. 기존 일일 보고와 Webhook은 삭제하지 않는다.
기준 시간과 여유값은 `config/prod.yaml`의 `gpu_price_alerts`를 바꾸고 PR·검증 후 적용한다.
시뮬레이션: `python -m unittest discover -s scripts/cost/tests -v` 및
`terraform -chdir=terraform/live/cost test`(mock provider, 실제 자원 생성 없음).

## 공식 참고

- [Spot 가격 API](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeSpotPriceHistory.html)
- [온디맨드 Price List API](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html)
- [Scheduler 시간대·cron](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html)
