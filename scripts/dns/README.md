# 관리 클러스터 DNS upstream 운영 (GPU-395)

## 원인과 영구 설정

노드의 systemd-resolved는 NodeLocal DNS를 사용하므로 `/run/systemd/resolve/resolv.conf`에 `169.254.25.10`이 포함될 수 있다. `dnsPolicy: Default`인 DNS Pod가 그 파일을 upstream으로 다시 사용하면 자기 참조가 생긴다. 노드의 NodeLocal 주소나 `loop` 플러그인을 제거해 우회하지 않는다.

Kubespray 고정 버전 v2.32.0의 `upstream_dns_servers`는 CoreDNS와 NodeLocal DNS의 기본 zone 전달 대상을 지정한다. 관리 inventory에 현재 uplink와 같은 `1.1.1.1`, `8.8.8.8`을 명시했다. 교육장/회사 DNS 정책이 바뀌면 먼저 도달성과 내부 zone 요구를 검토한다. `coredns_external_zones`와 `nodelocaldns_external_zones`에 Vault 전용 전달도 명시해 재배포 시 보존한다.

- Pod DNS: `169.254.25.10` 유지
- `cluster.local`, reverse zone: 기존 클러스터 DNS 경로 유지
- `vault.devoops.internal`: `172.30.0.1` 유지
- 기본 외부 zone: 지정한 upstream으로 직접 전달

## 기존 클러스터의 DNS만 보완

이번 문제만 고치려고 `run-cluster.sh` 전체를 실행하지 않는다. 전체 실행은 별도의 Kubernetes 버전·설정 변경을 포함할 수 있다. 다음 도구는 두 ConfigMap의 기본 zone `forward .`만 수정하며 노드 DNS, kubelet, DaemonSet, 조건부 zone을 변경하지 않는다. 관리자 kubeconfig가 있는 호스트에서 실행한다.

```bash
python3 scripts/dns/configure-upstreams.py plan \
  --context <관리-context> --expected-api https://172.30.0.120:6443 \
  --upstream 1.1.1.1 8.8.8.8 --backup-dir <새-비공개-백업경로>
# 위 결과와 두 대상·기존 upstream을 확인한 뒤 같은 인자로 apply
```

`plan`은 읽기 전용이다. `apply`는 변경 전후 Corefile을 0600 파일로 보존하고 resourceVersion과 기존 Corefile을 JSON Patch로 검사한다. 기본 zone이 여러 개거나 기존 upstream이 예상과 다르면 중단한다. ConfigMap 두 개의 변경은 하나의 원자적 작업이 아니므로 실패 시 어느 대상까지 변경됐는지 확인한다.

`rollback`은 같은 인자와 백업 경로를 사용한다. 현재 Corefile이 저장한 적용 결과와 같을 때만 이전 Corefile로 되돌리므로 다른 담당자의 후속 변경을 덮어쓰지 않는다.

## 검증

1. 모든 master/worker에서 실제 resolver·kubelet resolvConf·NodeLocal/CoreDNS 전달 경로를 대조한다.
2. 각 노드에서 NodeLocal 주소로 `github.com`, Kubernetes/Argo 내부 Service, Vault 이름을 UDP와 TCP로 조회한다. CoreDNS Service IP 직접 조회도 비교한다.
3. NodeLocal 6개 Pod의 Ready 상태, 일정 시간 동안 restartCount 증가와 새 loop FATAL 발생 여부를 확인한다. 과거 누적 재시작 횟수만으로 현재 장애라고 판정하지 않는다.
4. Argo repo-server 이름과 관련 Application 상태를 확인한다. Vault 정책·role 누락은 DNS와 별도 원인으로 취급한다.
5. Pod·노드 재부팅 및 전체 Kubespray 재배포는 별도 유지보수 시험이다. 수행하지 않았다면 검증 완료로 기록하지 않는다.

참고: https://coredns.io/plugins/loop/ , https://github.com/kubernetes-sigs/kubespray/tree/v2.32.0
