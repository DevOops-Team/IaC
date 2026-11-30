"""관리·모니터링 CoreDNS/NodeLocalDNS에 Vault 전용 조건부 전달만 추가한다."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

ZONE = 'vault.devoops.internal'
MARK = '# GPU-328 Vault DNS'

def desired(corefile, nodelocal):
    block = f'{MARK} begin\n{ZONE}:53 {{\n    errors\n    cache 5\n'
    if nodelocal:
        block += '    bind 169.254.25.10\n'
    block += f'    forward . 172.30.0.1\n}}\n{MARK} end\n'
    if ZONE in corefile:
        if corefile.startswith(block):
            return corefile
        raise ValueError('기존 Vault DNS zone 충돌: 자동 덮어쓰기 금지')
    if nodelocal and 'bind 169.254.25.10' not in corefile:
        raise ValueError('NodeLocalDNS bind 주소 사전 조건 불일치')
    if 'reload' not in corefile:
        raise ValueError('DNS reload 플러그인 확인 필요')
    return block + '\n' + corefile

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('mode', choices=['plan', 'apply', 'rollback'])
    p.add_argument('--context', required=True)
    p.add_argument('--expected-api', required=True, choices=['https://172.30.0.120:6443', 'https://172.30.0.30:6443'])
    p.add_argument('--backup-dir', required=True)
    a = p.parse_args()
    def k(args, body=None):
        r = subprocess.run(['kubectl', '--context', a.context, '--request-timeout=15s', *args],
                           input=json.dumps(body) if body is not None else None, capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError('kubectl DNS 처리 실패: 원본 설정·context 확인 필요')
        return r.stdout
    config = json.loads(k(['config', 'view', '--minify', '-o', 'json']))
    if config['clusters'][0]['cluster']['server'] != a.expected_api:
        raise ValueError('대상 클러스터 API 불일치')
    backup = Path(a.backup_dir)
    documents = []
    for name in ['coredns', 'nodelocaldns']:
        live = json.loads(k(['-n', 'kube-system', 'get', 'configmap', name, '-o', 'json']))
        before = live['data']['Corefile']
        if a.mode == 'rollback':
            after = before
            if before.startswith(f'{MARK} begin\n'):
                after = before.split(f'{MARK} end\n', 1)[1].lstrip('\n')
        else:
            after = desired(before, name == 'nodelocaldns')
        documents.append((name, live, before, after))
    for name, live, before, after in documents:
        if a.mode != 'plan' and before != after:
            backup.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = backup / f'{name}-before.json'
            if not path.exists():
                with path.open('x', encoding='utf-8') as f:
                    f.write(json.dumps(live, indent=2))
                path.chmod(0o600)
            live['data']['Corefile'] = after
            # 원래 resourceVersion을 유지하여 동시 변경이 있으면 409로 중단한다.
            k(['replace', '-f', '-'], live)
        print(json.dumps({'configmap': name, 'mode': a.mode, 'changed': before != after,
                          'api': a.expected_api, 'zone': ZONE, 'forward': '172.30.0.1',
                          'before_sha256': hashlib.sha256(before.encode()).hexdigest()}))

if __name__ == '__main__':
    main()
