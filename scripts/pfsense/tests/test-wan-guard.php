<?php
require_once(__DIR__ . '/../wan-guard.php');
function check(bool $v, string $why): void { if (!$v) { throw new RuntimeException($why); } }
function advance(array $s, ?bool $a, ?bool $b, int $from, int $to): array {
    for ($t = $from; $t <= $to; $t += 5) { $s = wg_decide($s, $a, $b, $t); }
    return $s;
}
$s = advance([], false, true, 100, 125);
check($s['action'] === 'none', '30초 미만의 실패에서 절체하면 안 됨');
$s = wg_decide($s, false, true, 130);
check($s['action'] === 'yield', '주 장애/대기 정상 지속 시 절체 필요');
$s = advance([], false, false, 100, 300);
check($s['action'] === 'none', '교육장 공통 장애에서는 절체 금지');
$s = advance([], false, null, 100, 300);
check($s['action'] === 'none', 'peer 확인 실패를 정상으로 취급 금지');
$s = advance([], false, true, 100, 125);
$s = wg_decide($s, true, true, 130);
check(!isset($s['bad_since']), '일시 회복으로 실패 연속성 초기화');
$s = advance([], false, true, 100, 125);
$s = wg_decide($s, false, true, 200);
check($s['action'] === 'none', '프로세스 정지 구간을 연속 측정으로 계산 금지');
$s = advance(['owned' => true], true, true, 100, 215);
check($s['action'] === 'none', '복귀는 120초 안정화 후');
$s = wg_decide($s, true, true, 220);
check($s['action'] === 'release', '안정화 120초 후 소유한 maintenance 해제');
$s = advance(['owned' => true], true, true, 100, 210);
$s = wg_decide($s, null, true, 215);
$s = wg_decide($s, true, true, 220);
check($s['action'] === 'none', 'unknown 발생 후 복귀 안정화 재측정');
$s = advance(['owned' => true], false, false, 100, 300);
check($s['action'] === 'none', '인계 후 공통 장애로 양쪽 maintenance 전환 금지');
echo "WAN guard 판정 시험 통과\n";
