#!/usr/bin/env python3
"""Root-only helper: preserve Patroni settings; add/remove three narrow TLS rules.

Read JSON stdin: {"action": "plan"|"apply"|"remove", "rules": [...]}.
Only the fixed manager rules may be changed. Output contains no credentials.
Run on all three DB nodes; PostgreSQL role changes replicate, pg_hba does not.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml

RULES = [f'hostssl gpuf_data vault_backend_rotator 172.30.0.{n}/32 scram-sha-256' for n in (81, 82, 83)]
CONFIG = Path('/etc/patroni/config.yml')


def transform(current, action, selected=None):
    rules = RULES if selected is None else selected
    if any(x not in RULES for x in rules):
        raise ValueError('Unsupported HBA rule')
    if action == 'apply':
        return list(current) + [r for r in rules if r not in current]
    if action == 'remove':
        return [r for r in current if r not in rules]
    if action == 'plan':
        return list(current)
    raise ValueError('Unsupported action')


def main():
    request = json.load(sys.stdin)
    data = yaml.safe_load(CONFIG.read_text())
    current = data['postgresql']['pg_hba']
    missing = [r for r in RULES if r not in current]
    action = request['action']
    result = transform(current, action, request.get('rules'))
    if result != current:
        stat = CONFIG.stat()
        data['postgresql']['pg_hba'] = result
        fd, name = tempfile.mkstemp(prefix='.gpu446-', dir=CONFIG.parent)
        try:
            os.fchmod(fd, 0o600)
            os.fchown(fd, stat.st_uid, stat.st_gid)
            with os.fdopen(fd, 'w') as f:
                yaml.safe_dump(data, f, sort_keys=False)
                f.flush(); os.fsync(f.fileno())
            os.replace(name, CONFIG)
            subprocess.run(['systemctl', 'reload', 'patroni'], check=True, capture_output=True)
        finally:
            if os.path.exists(name): os.unlink(name)
    print(json.dumps({'missing_rules': missing, 'manager_rules': [r for r in result if r in RULES], 'changed': result != current}))


if __name__ == '__main__':
    main()
