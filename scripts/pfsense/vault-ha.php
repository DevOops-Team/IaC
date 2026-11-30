<?php
/* GPU-328: 기존 CARP VIP에 Vault active-only TLS passthrough를 추가한다. */
const VH_DIR = '/conf/devoops-vault-ha';
const VH_MARK = '# DevOops GPU-328 Vault HA';

function vault_ha_snippet(): string {
    return VH_MARK . "\n" . <<<'CFG'
defaults devoops_vault_defaults
    mode tcp
    timeout connect 5s
    timeout client 5m
    timeout server 5m
    timeout check 3s

frontend devoops_vault_frontend
    bind 172.30.0.1:8200
    mode tcp
    default_backend devoops_vault_active

backend devoops_vault_active
    mode tcp
    option httpchk
    http-check send meth GET uri /v1/sys/health ver HTTP/1.1 hdr Host vault.devoops.internal
    http-check expect status 200
    default-server inter 2s fall 2 rise 2
    server vault1 172.30.0.81:8200 check check-ssl check-sni vault1 verify required verifyhost vault1 ca-file /conf/devoops-vault-ha/vault-ca-bundle.pem
    server vault2 172.30.0.82:8200 check check-ssl check-sni vault2 verify required verifyhost vault2 ca-file /conf/devoops-vault-ha/vault-ca-bundle.pem
    server vault3 172.30.0.83:8200 check check-ssl check-sni vault3 verify required verifyhost vault3 ca-file /conf/devoops-vault-ha/vault-ca-bundle.pem
CFG;
}

function vault_ha_plan(array $current, array $hosts): array {
    $advanced = base64_decode($current['advanced'] ?? '', true);
    if ($advanced === false || ($advanced !== '' && !str_starts_with($advanced, VH_MARK))) {
        throw new RuntimeException('기존 HAProxy advanced 설정이 있어 별도 통합 검토 필요');
    }
    foreach (['ha_backends', 'ha_pools'] as $key) {
        if (!empty($current[$key]['item'])) { throw new RuntimeException('기존 HAProxy frontend/backend와 충돌 검토 필요'); }
    }
    $desired = $current;
    $desired['enable'] = 'yes'; $desired['maxconn'] = '2000';
    $desired['sslcompatibilitymode'] = 'intermediate';
    $desired['advanced'] = base64_encode(vault_ha_snippet());
    // 양쪽에서 미리 기동하고 CARP 주소 소유권으로 수신한다.
    unset($desired['carpdev']);
    $dns = ['host' => 'vault', 'domain' => 'devoops.internal', 'ip' => '172.30.0.1',
            'descr' => 'GPU-328 Vault HA', 'aliases' => ''];
    $found = false;
    foreach ($hosts as $item) {
        if (($item['host'] ?? '') === 'vault' && ($item['domain'] ?? '') === 'devoops.internal') {
            if (($item['ip'] ?? '') !== '172.30.0.1') { throw new RuntimeException('기존 Vault DNS 주소 충돌'); }
            $found = true;
        }
    }
    if (!$found) { $hosts[] = $dns; }
    return ['haproxy' => $desired, 'hosts' => $hosts];
}

if (realpath($_SERVER['SCRIPT_FILENAME'] ?? '') !== __FILE__) { return; }
try {
    $mode = $argv[1] ?? '';
    if (!in_array($mode, ['plan','apply'], true)) { throw new RuntimeException('plan 또는 apply 필요'); }
    require_once('config.inc'); require_once('interfaces.inc'); require_once('filter.inc');
    require_once('unbound.inc'); require_once('services.inc'); require_once('/usr/local/pkg/haproxy/haproxy.inc');
    if (!function_exists('services_unbound_configure')) { throw new RuntimeException('DNS 구성 함수 확인 필요'); }
    $host = config_get_path('interfaces/lan/ipaddr');
    if (!in_array($host, ['172.30.0.2','172.30.0.3'], true)) { throw new RuntimeException('대상 방화벽 불일치'); }
    $vip = array_filter(config_get_path('virtualip/vip', []), fn($v) =>
        ($v['mode'] ?? '') === 'carp' && ($v['interface'] ?? '') === 'lan' && ($v['subnet'] ?? '') === '172.30.0.1');
    if (count($vip) !== 1 || !config_path_enabled('unbound', 'enable')) { throw new RuntimeException('LAN CARP 또는 DNS 사전 조건 불일치'); }
    $ca = VH_DIR . '/vault-ca-bundle.pem';
    if (!is_file($ca) || str_contains(file_get_contents($ca), 'PRIVATE KEY')) { throw new RuntimeException('공개 CA bundle 필요'); }
    $before = hash_file('sha256', '/conf/config.xml');
    $old = config_get_path('installedpackages/haproxy', []);
    $oldhosts = config_get_path('unbound/hosts', []);
    $plan = vault_ha_plan($old, $oldhosts);
    if ($host === '172.30.0.2') { $plan['haproxy']['enablesync'] = 'yes'; }
    else { unset($plan['haproxy']['enablesync']); }
    $rules = config_get_path('filter/rule', []);
    $desiredRule = ['type'=>'pass','interface'=>'lan','ipprotocol'=>'inet','protocol'=>'tcp',
        'source'=>['network'=>'lan'],'destination'=>['address'=>'172.30.0.1','port'=>'8200'],
        'descr'=>'GPU-328 Vault HA LAN'];
    $matching = array_filter($rules, fn($r)=>($r['descr'] ?? '')===$desiredRule['descr']);
    foreach ($matching as $rule) {
        foreach ($desiredRule as $k=>$v) { if (($rule[$k] ?? null)!=$v) { throw new RuntimeException('관리 방화벽 규칙 드리프트'); } }
    }
    if (count($matching)>1) { throw new RuntimeException('중복 관리 규칙'); }
    $changed = $old !== $plan['haproxy'] || $oldhosts !== $plan['hosts'] || !$matching;
    // 전체 config 변경 전 실제 HAProxy 구문 검사. config는 이 프로세스 메모리에서만 후보로 변경한다.
    config_set_path('installedpackages/haproxy', $plan['haproxy']);
    $messages='';
    if (!haproxy_check_and_run($messages, false)) { throw new RuntimeException('HAProxy 후보 구문 검사 실패: '.strip_tags($messages)); }
    if ($mode==='apply' && $changed) {
        if (($argv[2] ?? '')!==$before) { throw new RuntimeException('config CAS 불일치: plan 다시 실행 필요'); }
        umask(0077);$backup='/root/devoops-vault-ha-20261130/apply-'.gmdate('Ymd-His').'-'.bin2hex(random_bytes(3)).'.xml';
        if (!copy('/conf/config.xml',$backup) || hash_file('sha256',$backup)!==$before) { throw new RuntimeException('백업 실패'); }
        if (hash_file('sha256','/conf/config.xml')!==$before) { throw new RuntimeException('동시 설정 변경'); }
        if (!$matching) {
            $desiredRule['tracker']=(string)time();
            while(in_array($desiredRule['tracker'],array_column($rules,'tracker'))) $desiredRule['tracker']=(string)((int)$desiredRule['tracker']+1);
            $rules[]=$desiredRule;
        }
        config_set_path('unbound/hosts',$plan['hosts']);config_set_path('filter/rule',$rules);
        if (write_config('GPU-328 Vault active-only TLS passthrough and internal DNS')===false) { throw new RuntimeException('설정 쓰기 실패'); }
    }
    if ($mode==='apply') {
        services_unbound_configure();filter_configure();
        if (!haproxy_check_and_run($messages, true)) { throw new RuntimeException('HAProxy 시작 실패: '.strip_tags($messages)); }
    }
    echo json_encode(['mode'=>$mode,'host'=>$host,'changed'=>$changed,'config_sha256'=>$before,
        'endpoint'=>'vault.devoops.internal:8200','vip'=>'172.30.0.1','tls'=>'passthrough',
        'health'=>'HTTPS 200 only'],JSON_UNESCAPED_SLASHES)."\n";
} catch (Throwable $e) { fwrite(STDERR,$e->getMessage()."\n"); exit(1); }
