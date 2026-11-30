# Vault 내부 HA 접속 주소 (GPU-328)

관리·모니터링 클러스터의 공용 주소는 `https://vault.devoops.internal:8200`, IP는 기존 LAN CARP VIP `172.30.0.1`이다. pfSense 두 대에 HAProxy를 미리 실행하고 CARP 주소 소유권으로 수신 장비를 정한다. 새 VIP나 WAN 공개 포트는 만들지 않는다.

## 전달과 상태 검사

HAProxy는 TCP TLS passthrough로 Vault `.81/.82/.83:8200`에 전달한다. 클라이언트 TLS는 Vault에서 종료한다. 별도 HTTPS `/v1/sys/health` 검사는 **200만** 허용하여 active 노드만 선택한다. standby의 429, sealed의 503은 제외한다. `standbyok`는 사용하지 않는다. Raft 8201은 VM끼리 직접 통신한다.

공개 CA 묶음은 양쪽 `/conf/devoops-vault-ha/vault-ca-bundle.pem`에 준비한다. 상태 검사는 `verify required`, 노드별 SNI·`verifyhost vault1/2/3`으로 인증서를 확인한다. 개인 키는 복사하지 않는다. 새 인증서에는 노드 이름 SAN과 공용 이름 `vault.devoops.internal` SAN이 필요하다. CA 교체 시 양쪽 파일도 갱신한다. 이 파일은 XMLRPC 설정 복제로 배포되지 않는다.

## 적용

기존 설정 백업 후 pfSense의 HAProxy 패키지를 설치한다. 기존 HAProxy frontend/backend나 다른 advanced 설정이 있으면 스크립트가 중단하므로 먼저 통합 설계를 검토한다. 공개 CA 파일을 배포하고 **대기 → 주** 순서로 실행한다.

```sh
php vault-ha.php plan
php vault-ha.php apply <plan에 나온 config_sha256>
```

후보 HAProxy 구문 검사, 설정 해시 대조, 비공개 config 백업 후 기본 패키지 API로 적용한다. LAN→VIP TCP8200 규칙과 Unbound host override만 추가한다. 주 장비의 HAProxy 설정 동기화를 켜지만 패키지 설치·CA 파일·DNS 설정은 양쪽에서 확인해야 한다.

CoreDNS와 NodeLocalDNS는 관리·모니터링 **각각** 다음 도구로 전용 도메인 전달 블록을 추가한다. 기존 기본 전달 대상은 유지한다. 관리 API는 `.120:6443`, 모니터링 API는 `.30:6443`이다.

```sh
python3 configure-vault-dns.py plan --context <관리자-context> --expected-api https://172.30.0.120:6443 --backup-dir <비공개-백업경로>
python3 configure-vault-dns.py apply --context <관리자-context> --expected-api https://172.30.0.120:6443 --backup-dir <비공개-백업경로>
```

모니터링도 해당 API로 별도 실행한다. 도구는 대상 API를 확인하고 원본 resourceVersion으로 동시 변경을 방지한다. GitOps 또는 Kubespray로 DNS ConfigMap을 다시 배포하면 이 블록도 유지되도록 해당 관리 주체와 조율한다.

## 2026-11-30 검증과 인계

- 양쪽 HAProxy에서 vault1만 L7OK/200, vault2·3은 L7STS/429 확인.
- 관리·모니터링 테스트 Pod에서 DNS→`.1`, TCP8200 확인.
- 주를 유지보수 상태로 전환하여 대기 MASTER에서도 두 클러스터 DNS·TCP 및 CA 검증 HTTPS200 확인. 이후 주 MASTER/대기 BACKUP 원복, 시험 Pod 삭제.
- 현재 인증서는 공용 이름 SAN이 없어 **공용 이름 TLS 검증은 아직 실패**한다. HTTPS200 시험은 VIP로 연결하되 기존 `vault1` 이름을 검증했다. 무중단·정확한 절체 시간 또는 Vault 리더 절체/VSO 재동기화 완료를 의미하지 않는다.
- Vault 담당자가 공용 이름 인증서와 VSO CA 신뢰를 준비한 뒤 VaultConnection을 변경하고 리더 절체·VSO 재동기화를 검증한다. 그 전에는 기존 VSO 주소를 유지한다.

## 원복

DNS 도구의 `rollback`은 이 도구가 추가한 전용 블록만 제거한다. 방화벽에서는 `GPU-328 Vault HA LAN` 규칙, 해당 Vault host override, 이 작업의 HAProxy advanced 블록을 확인해 제거하고 기본 패키지 적용을 실행한다. 공유 CARP VIP 자체는 삭제하지 않는다. 전체 config.xml 복원은 이후 다른 변경까지 되돌리므로 현재 설정과 비교 후 수행한다. 최초 백업은 양쪽 `/root/devoops-vault-ha-20261130/config-before.xml`이며 권한은 root 전용이다.
