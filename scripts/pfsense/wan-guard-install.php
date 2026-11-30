<?php
/* 파일/전용 SSH 키를 먼저 준비하고 --install 또는 --remove를 명시한다. */
require_once('config.inc'); require_once('services.inc'); require_once('gwlb.inc');
$mode = $argv[1] ?? '';
if (!in_array($mode, ['--install', '--remove'], true)) { throw new RuntimeException('명시적 모드 필요'); }
$dir = '/conf/devoops-wan-guard';
$primary = config_get_path('interfaces/lan/ipaddr') === '172.30.0.2';
$secondary = config_get_path('interfaces/lan/ipaddr') === '172.30.0.3';
if (!$primary && !$secondary) { throw new RuntimeException('대상 방화벽 식별 실패'); }
$command = '/usr/bin/lockf -t 0 /var/run/devoops-wan-run.lock /bin/sh ' . $dir . '/wan-guard-run.sh';
$items = config_get_path('cron/item', []);
$filtered = array_values(array_filter($items, fn($i) => ($i['command'] ?? '') !== $command));
$changed = false;
if ($mode === '--install') {
    if (!is_file($dir . '/wan-guard.php')) { throw new RuntimeException('실행 파일 없음'); }
    if ($primary && (!is_file($dir . '/peer_ed25519') || !is_file($dir . '/known_hosts'))) {
        throw new RuntimeException('전용 peer 키/검증된 호스트 키 없음');
    }
    if ($secondary) {
        $public = trim(file_get_contents($dir . '/peer.pub'));
        if (!preg_match('/^ssh-ed25519 [A-Za-z0-9+\/=]+ GPU314-WAN-GUARD$/D', $public)) {
            throw new RuntimeException('전용 공개 키 형식 불일치');
        }
        $entry = 'from="172.30.0.2",restrict,command="/usr/local/bin/php ' . $dir . '/wan-guard.php --probe" ' . $public;
        $users = config_get_path('system/user', []); $adminFound = false;
        foreach ($users as &$user) {
            if ((string)($user['uid'] ?? '') !== '0') { continue; }
            $adminFound = true;
            $keys = base64_decode($user['authorizedkeys'] ?? '', true);
            if ($keys === false) { throw new RuntimeException('기존 authorizedkeys 해독 실패'); }
            $lines = array_values(array_filter(explode("\n", $keys),
                fn($line) => trim($line) !== '' && !str_ends_with(trim($line), ' GPU314-WAN-GUARD')));
            $lines[] = $entry; $new = implode("\n", $lines) . "\n";
            $changed = $changed || $keys !== $new;
            $user['authorizedkeys'] = base64_encode($new);
            file_put_contents('/root/.ssh/authorized_keys', $new);
            chmod('/root/.ssh/authorized_keys', 0600);
        }
        unset($user);
        if (!$adminFound) { throw new RuntimeException('UID0 관리자 없음'); }
        config_set_path('system/user', $users);
    }
    $gateways = config_get_path('gateways/gateway_item', []);
    $found = false;
    foreach ($gateways as &$gw) {
        if (($gw['name'] ?? '') !== 'WANGW') { continue; }
        if (($gw['monitor'] ?? '') !== '8.8.8.8' || isset($gw['monitor_disable']) ||
            ($gw['gateway'] ?? '') !== '10.255.255.1' || ($gw['interface'] ?? '') !== 'wan') {
            throw new RuntimeException('WANGW/Monitor IP 사전 설정 불일치');
        }
        $found = true;
        if (!isset($gw['action_disable'])) { $gw['action_disable'] = ''; $changed = true; }
    }
    unset($gw);
    if (!$found) { throw new RuntimeException('WANGW 없음'); }
    config_set_path('gateways/gateway_item', $gateways);
    if ($primary) {
        $filtered[] = ['minute' => '*', 'hour' => '*', 'mday' => '*', 'month' => '*',
            'wday' => '*', 'who' => 'root', 'command' => $command];
    }
} else {
    if (is_file($dir . '/enabled')) { unlink($dir . '/enabled'); }
    if (config_get_path('devoops_wan_guard/owns_maintenance') === 'yes') {
        throw new RuntimeException('소유한 maintenance가 남아 있음: 정상 경로 확인 후 해제 필요');
    }
}
config_set_path('cron/item', $filtered);
$changed = $changed || $filtered !== $items;
if ($changed) { write_config('GPU-314 WAN guard ' . $mode); }
configure_cron();
if ($mode === '--install') { setup_gateways_monitor(); }
echo json_encode(['primary' => $primary, 'changed' => $changed, 'mode' => $mode]) . "\n";
