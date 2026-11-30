<?php
require __DIR__ . '/../vault-ha.php';
function check_vault($condition) { if (!$condition) throw new RuntimeException('Vault HA assertion failed'); }
$p = vault_ha_plan([], []);
check_vault(count($p['hosts']) === 1);
check_vault(vault_ha_plan($p['haproxy'], $p['hosts']) === $p);
$s = vault_ha_snippet();
check_vault(str_contains($s, 'http-check expect status 200'));
check_vault(!str_contains($s, 'standbyok'));
check_vault(str_contains($s, 'bind 172.30.0.1:8200' . "\n"));
check_vault(!preg_match('/^\s*(bind|server).*\s ssl(?:\s|$)/m', $s));
check_vault(substr_count($s, 'verify required verifyhost vault') === 3);
foreach ([[['advanced'=>base64_encode('foreign')], []], [['ha_pools'=>['item'=>[['name'=>'existing']]]], []], [[], [['host'=>'vault','domain'=>'devoops.internal','ip'=>'172.30.0.9']]]] as [$current, $hosts]) {
    $refused = false;
    try { vault_ha_plan($current, $hosts); } catch (RuntimeException $e) { $refused = true; }
    check_vault($refused);
}
echo "Vault HA policy tests passed\n";
