#!/usr/bin/env python3
"""Configure only Backend's two Vault static DB roles; no secret output.

Run on an authenticated Vault CLI host. New connection password is JSON stdin:
{"manager_password": "..."}. No password appears in argv or normal output.
Creating a static role rotates its DB password immediately. Prepare VSO and
the documented recovery path before using --apply. Read-only status is default.
"""
import argparse
import json
import subprocess
import sys

MOUNT = 'database-backend'
CONNECTION = 'backend'
PERIOD = 604800
TARGETS = {'backend-db': 'backend_ro', 'backend-operator-db': 'backend_auth'}
STATEMENT = "SELECT vault_rotation.rotate_backend_password('{{name}}', '{{password}}');"
PASSWORD_POLICY = '''length = 40
rule "charset" {
  charset = "abcdefghijklmnopqrstuvwxyz"
  min-chars = 1
}
rule "charset" {
  charset = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
  min-chars = 1
}
rule "charset" {
  charset = "0123456789"
  min-chars = 1
}
'''


class VaultError(RuntimeError):
    pass


def vault(*args, payload=None, missing=False):
    p = subprocess.run(['vault', *args], input=None if payload is None else json.dumps(payload),
                       text=True, capture_output=True, timeout=45)
    if p.returncode:
        # Never include CLI output: errors can contain connection strings/passwords.
        if missing and ('No value found at' in p.stderr or 'no value found' in p.stderr.lower()):
            return None
        raise VaultError('Vault operation failed: ' + ' '.join(args[:2]))
    return json.loads(p.stdout) if p.stdout.lstrip().startswith('{') else {}


def acl(name):
    if name not in TARGETS:
        raise ValueError('unknown role')
    return f'path "{MOUNT}/static-creds/{name}" {{\n  capabilities = ["read"]\n}}\n'


def role_spec(name):
    return {'db_name': CONNECTION, 'username': TARGETS[name], 'rotation_period': PERIOD,
            'rotation_statements': [STATEMENT]}


def check_role(name, data):
    wanted = role_spec(name)
    if any(data.get(k) != v for k, v in wanted.items()):
        raise VaultError('Existing role configuration differs: ' + name)


def configure(manager_password=None):
    mounts = vault('secrets', 'list', '-format=json')
    if MOUNT + '/' not in mounts:
        vault('secrets', 'enable', '-path=' + MOUNT, 'database')
    elif mounts[MOUNT + '/']['type'] != 'database':
        raise VaultError('Refusing to replace a different secrets engine')
    config_path = f'{MOUNT}/config/{CONNECTION}'
    existing = vault('read', '-format=json', config_path, missing=True)
    want = {'plugin_name': 'postgresql-database-plugin',
            'allowed_roles': sorted(TARGETS), 'username': 'vault_backend_rotator',
            'connection_url': 'postgresql://{{username}}:{{password}}@172.30.0.49:5432/gpuf_data?sslmode=require',
            'password_policy': 'backend-db-rotation'}
    if existing:
        actual = existing['data']; details = actual.get('connection_details', {})
        for key in ('username', 'connection_url'):
            if details.get(key) != want[key]:
                raise VaultError('Existing database connection differs: ' + key)
        if sorted(actual.get('allowed_roles', [])) != want['allowed_roles']:
            raise VaultError('Existing allowed_roles differs')
        if actual.get('password_policy') != want['password_policy']:
            raise VaultError('Existing password policy differs')
    else:
        if not manager_password:
            raise VaultError('New DB connection requires manager_password on stdin')
        vault('write', '-format=json', 'sys/policies/password/backend-db-rotation', '-',
              payload={'policy': PASSWORD_POLICY})
        vault('write', '-format=json', config_path, '-',
              payload=dict(want, password=manager_password, verify_connection=True))
    # Read all existing roles before creating anything that rotates a password.
    existing_roles = {}
    for name in TARGETS:
        old = vault('read', '-format=json', f'{MOUNT}/static-roles/{name}', missing=True)
        if old:
            check_role(name, old['data'])
        existing_roles[name] = old
    for name in TARGETS:
        if not existing_roles[name]:
            vault('write', '-format=json', f'{MOUNT}/static-roles/{name}', '-', payload=role_spec(name))
        vault('write', '-format=json', f'sys/policies/acl/{name}-read', '-', payload={'policy': acl(name)})
    return status()


def status():
    out = {}
    for name in TARGETS:
        role = vault('read', '-format=json', f'{MOUNT}/static-roles/{name}')['data']
        check_role(name, role)
        creds = vault('read', '-format=json', f'{MOUNT}/static-creds/{name}')['data']
        if creds.get('username') != TARGETS[name] or not creds.get('password'):
            raise VaultError('Invalid static credentials: ' + name)
        out[name] = {k: creds.get(k) for k in ('username', 'rotation_period', 'ttl', 'last_vault_rotation')}
    return out


def rotate(name):
    if name not in TARGETS:
        raise ValueError('unknown role')
    vault('write', '-force', '-format=json', f'{MOUNT}/rotate-role/{name}')
    return status()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--manager-password-stdin', action='store_true')
    parser.add_argument('--rotate', choices=TARGETS)
    args = parser.parse_args()
    if args.rotate and not args.apply:
        parser.error('--rotate requires --apply')
    try:
        secret = json.load(sys.stdin).get('manager_password') if args.manager_password_stdin else None
        result = rotate(args.rotate) if args.rotate else configure(secret) if args.apply else status()
        print(json.dumps(result, indent=2))
    except (VaultError, ValueError, subprocess.TimeoutExpired):
        print('Backend rotation operation failed; inspect sanitized status and follow recovery runbook.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
