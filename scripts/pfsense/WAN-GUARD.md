# 독립 WAN 장애와 CARP 자동 절체 — GPU-314

## 목적과 동작

주 pfSense가 살아 있으나 pve4 Wi-Fi/NAT 이후의 출구만 고장 나는 경우를 다룬다.
LAN CARP 광고 소실에 의한 장비 장애 절체는 기존 CARP가 처리한다.
교육장 인터넷 전체 장애는 복구 가능한 범위 밖이다. 이 경우 두 출구가 모두 실패하므로 새 절체를 하지 않는다.

| 조건 | 동작 |
|---|---|
| 주 WAN 두 대상 모두 실패가 30초 이상, 대기 출구 정상 15초 이상 | 주를 CARP maintenance로 전환, 대기가 인계 |
| 주의 두 대상 중 하나라도 응답 | 주 WAN을 사용 가능한 것으로 판단 |
| 대기 probe 실패·SSH 불가·대기 maintenance·CARP 상태 불명 | 정상 대기로 인정하지 않고 인계 보류 |
| 양쪽 WAN 모두 실패 | 기존 역할 유지, 절체 반복 방지 |
| 자동 인계 후 주 WAN 정상 상태가 120초 이상 지속 | 이 guard가 설정한 maintenance만 해제하여 주 복귀 |
| 사용자가 별도로 설정한 maintenance | guard가 해제하지 않음 |

주에서만 cron이 매분 `wan-guard-run.sh`를 시작하고 약 5초 간격으로 검사한다.
실제 검사 간격에는 ping·SSH 실행시간이 더해지므로 위 시간은 최소 지속 조건이며 복구 시간 보장이 아니다.
검사 공백이 25초를 넘거나 시계가 역행하면 연속 상태 시간을 초기화한다.
각 tick은 독립 PHP 프로세스이고 파일 잠금으로 중복 실행을 막는다.

두 노드의 `WANGW` Monitor IP는 `8.8.8.8`을 유지한다.
dpinger는 화면에서 상태·손실을 보여주며, CARP guard는 같은 WAN 출구로 `8.8.8.8`과 `1.1.1.1`에 직접 ICMP 검사를 한다.
`WANGW`의 `Disable Gateway Monitoring Action`은 체크한다. dpinger 자체의 IPsec 재시작 동작과 별도 guard 절체가 동시에 발생하지 않도록 한다.
VTI gateway의 설정은 변경하지 않는다. BGP·EKS API 확인은 별도로 필요하다.

## 현재 환경에 한정한 사전 조건

- 주 LAN `172.30.0.2`/대기 `.3`, LAN CARP VIP `.1`, `vtnet1`의 VHID 1.
- 양쪽 WAN은 **서로 분리된** `10.255.255.2/30`, gateway `10.255.255.1`, interface `vtnet0`.
- 두 검사 대상의 실제 route가 각 장비의 WAN을 사용해야 한다. 다른 출구로 바뀌면 unknown으로 판단한다.
- IPsec·FRR의 기존 CARP 이벤트 연동이 이미 구성되어 있어야 한다. 이 스크립트는 터널·BGP 설정을 만들지 않는다.
- 이 코드는 위 식별값을 의도적으로 고정한다. 다른 환경에 복사할 때는 코드·검증·운영 절차를 함께 수정한다.

## 설치

1. 양쪽 `/conf/config.xml`, 기존 root authorized_keys, cron을 root 전용 폴더에 백업한다. 기존 SSH 관리 경로와 콘솔 복구 수단을 확인한다.
2. 양쪽 `/conf/devoops-wan-guard`를 `0700`으로 만들고 `wan-guard.php`, `wan-guard-run.sh`, `wan-guard-install.php`를 `0600`으로 복사한다.
3. 주에서 이 작업 전용 Ed25519 키를 생성한다. 개인 키는 주 장비 안에만 남긴다.

   ```sh
   umask 077
   ssh-keygen -q -t ed25519 -N '' -C GPU314-WAN-GUARD -f /conf/devoops-wan-guard/peer_ed25519
   ```

4. 공개 키 파일만 대기의 `/conf/devoops-wan-guard/peer.pub`로 전달한다. 주의 `known_hosts`에는 기존에 검증한 대기 호스트 키를 `172.30.0.3` 이름으로 등록한다. 미검증 ssh-keyscan 결과를 바로 신뢰하지 않는다.
5. PHP 문법·순수 판정 시험 및 양쪽 `php wan-guard.php --probe`의 `healthy:true`를 확인한다.
6. 대기에서 먼저 `php /conf/devoops-wan-guard/wan-guard-install.php --install`, 다음 주에서 같은 명령을 실행한다.
   대기는 기존 UID0 관리자 키를 보존하면서 전용 키를 config와 실제 authorized_keys에 추가한다.
   전용 키는 출발지 `.2`로 제한하고 `restrict`와 강제 `--probe` 명령을 사용한다. 셸·포워딩 용도로 쓸 수 없다.
7. 주에서 전용 키와 strict host checking으로 대기의 probe가 정상인지 확인한다. 이후 주에만 `touch /conf/devoops-wan-guard/enabled`를 실행한다.
8. `/var/run/devoops-wan-guard.json`의 양쪽 healthy, `/etc/crontab`의 주 cron 등록을 확인한다. 대기는 probe만 제공하며 cron·enabled 파일을 만들지 않는다.

설치 파일과 키는 XMLRPC나 config.xml 백업만으로 복원되지 않는다. 재구축 시 코드 재설치·키 재발급이 필요하다.
cron·monitor 설정·전용 공개 키·maintenance 소유권은 config.xml에 보존한다.
재부팅 후 cron이 다시 동작하며, 이미 guard가 인계한 maintenance는 정상 상태를 재측정할 때까지 유지한다.
부팅 전체 재시험과 pfSense 업그레이드 호환성은 별도 검증한다.

## 확인과 중지

```sh
cat /var/run/devoops-wan-guard.json
php /conf/devoops-wan-guard/wan-guard.php --probe
ifconfig vtnet1
```

이벤트는 `devoops-wan-guard` 태그로 system log에 남는다.
WAN 정상 복귀만으로 VPN 복구 완료를 선언하지 않는다. 주 MASTER → BGP 두 연결/경로 수신 → EKS API 실제 응답 순서로 확인한다.

수동 점검을 시작할 때는 주의 `enabled` 파일을 먼저 제거해 자동 개입을 멈춘다.
guard 소유 maintenance가 남아 있으면 WAN 정상·현재 역할을 확인한 뒤
`php /conf/devoops-wan-guard/wan-guard.php --release`로 해제한다. 이 명령은 주 WAN이 정상이고 guard가 소유한 상태일 때만 maintenance와 소유권을 함께 정리한다.
단순히 demotion 값을 0으로 덮어쓰거나 양쪽을 동시에 maintenance로 두지 않는다.
`wan-guard-install.php --remove`는 enabled와 cron을 제거하되 소유 maintenance가 남아 있으면 중단한다.
Monitor IP와 키는 자동 삭제하지 않는다. 전용 공개 키 제거 시 `GPU314-WAN-GUARD` 행만 config와 실제 authorized_keys에서 제거하고 기존 관리자 키는 보존한다.

## 검증

```sh
php -l scripts/pfsense/wan-guard.php
php -l scripts/pfsense/wan-guard-install.php
sh -n scripts/pfsense/wan-guard-run.sh
php scripts/pfsense/tests/test-wan-guard.php
```

순수 시험은 단기 실패·공통 장애·peer unknown·검사 공백·복귀 안정화를 다룬다.
운영 시험은 실행 중인 학습과 신규 제출을 확인하고, 독립 관리 경로·자동 차단 해제 타이머를 확보한 뒤 진행한다.
CARP 전환과 EKS API 회복 시간을 구분한다. 관측값은 서비스 SLA가 아니다.

참고: [Gateway Settings](https://docs.netgate.com/pfsense/en/latest/routing/gateway-configure.html),
[CARP Maintenance](https://docs.netgate.com/pfsense/en/latest/monitoring/status/carp.html).
