<?php
/* GPU-314: 단독 WAN 장애에서만 주 CARP를 양보한다. 외부 입력은 받지 않는다. */
const WG_DIR = '/conf/devoops-wan-guard';
const WG_STATE = '/var/run/devoops-wan-guard.json';

// 순수 상태 전이: unknown은 성공/실패의 연속성을 끊고 기존 인계 상태를 유지한다.
function wg_decide(array $s, ?bool $local, ?bool $peer, int $now): array {
    $gap = !isset($s['last']) || $now - $s['last'] > 25 || $now < $s['last'];
    if ($gap) { unset($s['bad_since'], $s['good_since'], $s['peer_since']); }
    $s['last'] = $now;
    foreach (['bad_since' => $local === false, 'good_since' => $local === true,
              'peer_since' => $peer === true] as $key => $condition) {
        if ($condition) { $s[$key] ??= $now; } else { unset($s[$key]); }
    }
    $s['action'] = 'none';
    if (!empty($s['owned'])) {
        if (isset($s['good_since']) && $now - $s['good_since'] >= 120) {
            $s['action'] = 'release';
        }
    } elseif (isset($s['bad_since'], $s['peer_since']) &&
              $now - $s['bad_since'] >= 30 && $now - $s['peer_since'] >= 15) {
        $s['action'] = 'yield';
    }
    return $s;
}

function wg_exec(string $command, ?int &$code = null): string {
    $lines = []; exec($command . ' 2>/dev/null', $lines, $code);
    return implode("\n", $lines);
}

function wg_boot(): void {
    require_once('config.inc'); require_once('interfaces.inc');
}

function wg_probe(): array {
    wg_boot();
    $gw = null;
    foreach (config_get_path('gateways/gateway_item', []) as $item) {
        if (($item['name'] ?? '') === 'WANGW') { $gw = $item; break; }
    }
    // 예상 WAN 경로가 아니면 다른 출구를 정상 출구로 오인하지 않는다.
    $route = wg_exec('/sbin/route -n get 8.8.8.8');
    $valid = $gw && ($gw['interface'] ?? '') === 'wan' &&
        ($gw['monitor'] ?? '') === '8.8.8.8' && !isset($gw['monitor_disable']) &&
        preg_match('/gateway:\s+10\.255\.255\.1\b/', $route) &&
        preg_match('/interface:\s+vtnet0\b/', $route) &&
        get_interface_ip('wan') === '10.255.255.2';
    $carp = wg_exec('/sbin/ifconfig vtnet1');
    $role = preg_match('/carp: (MASTER|BACKUP) vhid 1\b/', $carp, $m) ? $m[1] : 'UNKNOWN';
    $maintenance = config_path_enabled('', 'virtualip_carp_maintenancemode');
    if (!$valid) { return ['healthy' => null, 'role' => $role, 'maintenance' => $maintenance]; }
    // 기본 감시 대상의 일시적인 ICMP 장애가 단독 절체를 만들지 않도록 두 대상을 확인.
    // 보조 대상도 같은 WAN 게이트웨이를 사용하는지 매번 검증한다.
    $second = wg_exec('/sbin/route -n get 1.1.1.1');
    if (!preg_match('/gateway:\s+10\.255\.255\.1\b/', $second) ||
        !preg_match('/interface:\s+vtnet0\b/', $second)) {
        return ['healthy' => null, 'role' => $role, 'maintenance' => $maintenance];
    }
    $ok = false;
    foreach (['8.8.8.8', '1.1.1.1'] as $target) {
        wg_exec('/sbin/ping -n -S 10.255.255.2 -c 1 -W 1000 ' . $target, $rc);
        $ok = $ok || $rc === 0;
    }
    return ['healthy' => $ok, 'role' => $role, 'maintenance' => $maintenance];
}

function wg_peer(): array {
    $cmd = '/bin/timeout 8 /usr/bin/ssh -F /dev/null -T -i ' . WG_DIR . '/peer_ed25519' .
        ' -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes' .
        ' -o UserKnownHostsFile=' . WG_DIR . '/known_hosts' .
        ' -o ConnectTimeout=3 -o ConnectionAttempts=1 root@172.30.0.3 probe';
    $out = wg_exec($cmd, $rc);
    $value = $rc === 0 ? json_decode($out, true) : null;
    if (!is_array($value) || !array_key_exists('healthy', $value) ||
        !in_array($value['healthy'], [true, false, null], true)) {
        return ['healthy' => null, 'role' => 'UNKNOWN', 'maintenance' => true];
    }
    return $value;
}

function wg_save(array $s): void {
    $tmp = WG_STATE . '.tmp';
    if (file_put_contents($tmp, json_encode($s, JSON_PRETTY_PRINT)) === false) {
        throw new RuntimeException('상태 기록 실패');
    }
    chmod($tmp, 0600); rename($tmp, WG_STATE);
}

function wg_tick(): void {
    wg_boot();
    if (!is_file(WG_DIR . '/enabled')) { return; }
    if (config_get_path('interfaces/lan/ipaddr') !== '172.30.0.2') {
        throw new RuntimeException('주 방화벽에서만 실행 가능');
    }
    $s = is_file(WG_STATE) ? json_decode(file_get_contents(WG_STATE), true) : [];
    if (!is_array($s)) { throw new RuntimeException('상태 파일 손상: 수동 확인 필요'); }
    $owned = config_get_path('devoops_wan_guard/owns_maintenance') === 'yes';
    $local = wg_probe(); $peer = wg_peer();
    $s['owned'] = $owned;
    // 사용자가 수동으로 해제했다면 다시 잡지 않고 소유권을 정리한다.
    if ($owned && !$local['maintenance']) {
        config_del_path('devoops_wan_guard/owns_maintenance');
        write_config('GPU-314 WAN guard: manual maintenance release detected');
        wg_save([]); return;
    }
    $eligible = !$peer['maintenance'] && in_array($peer['role'], ['MASTER', 'BACKUP'], true);
    $s = wg_decide($s, $local['healthy'], $eligible ? $peer['healthy'] : null, time());
    $s['local'] = $local; $s['peer'] = $peer;
    if ($s['action'] === 'yield' && !$local['maintenance'] && $local['role'] === 'MASTER') {
        // 소유권과 maintenance 플래그를 한 번의 config 쓰기로 함께 보존한다.
        config_set_path('devoops_wan_guard/owns_maintenance', 'yes');
        interfaces_carp_set_maintenancemode(true);
        $s['owned'] = true;
        openlog('devoops-wan-guard', LOG_PID, LOG_DAEMON);
        syslog(LOG_WARNING, 'GPU-314 primary WAN failed >=30s; peer healthy >=15s; yielded CARP');
    } elseif ($s['action'] === 'release' && $owned && $local['maintenance']) {
        config_del_path('devoops_wan_guard/owns_maintenance');
        interfaces_carp_set_maintenancemode(false);
        $s['owned'] = false;
        openlog('devoops-wan-guard', LOG_PID, LOG_DAEMON);
        syslog(LOG_NOTICE, 'GPU-314 primary WAN healthy >=120s; released owned maintenance');
    }
    wg_save($s);
}

function wg_release(): void {
    wg_boot();
    if (config_get_path('interfaces/lan/ipaddr') !== '172.30.0.2' ||
        config_get_path('devoops_wan_guard/owns_maintenance') !== 'yes') {
        throw new RuntimeException('이 guard가 소유한 주 maintenance가 아님');
    }
    $local = wg_probe();
    if ($local['healthy'] !== true) { throw new RuntimeException('주 WAN 정상 확인 필요'); }
    config_del_path('devoops_wan_guard/owns_maintenance');
    if ($local['maintenance']) { interfaces_carp_set_maintenancemode(false); }
    else { write_config('GPU-314 WAN guard: release stale ownership'); }
    wg_save([]);
}

if (realpath($_SERVER['SCRIPT_FILENAME'] ?? '') === __FILE__) {
    $mode = $argv[1] ?? '';
    try {
        if ($mode === '--probe') { echo json_encode(wg_probe()) . "\n"; }
        elseif (in_array($mode, ['--tick', '--release'], true)) {
            $lock = fopen('/var/run/devoops-wan-guard.lock', 'c');
            if (!flock($lock, LOCK_EX | LOCK_NB)) { throw new RuntimeException('다른 tick 실행 중'); }
            if ($mode === '--tick') { wg_tick(); } else { wg_release(); }
        } else { throw new RuntimeException('--probe, --tick 또는 --release 필요'); }
    } catch (Throwable $e) {
        fwrite(STDERR, 'WAN guard: ' . $e->getMessage() . "\n"); exit(1);
    }
}
