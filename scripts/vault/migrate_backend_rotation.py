#!/usr/bin/env python3
"""Explicit, recoverable migration of the two Backend password consumers.

Requires paramiko, PyYAML, local kubectl, known SSH host keys,
Vault CLI login on vault1, sudo PostgreSQL access on the current primary.
SSH/sudo password is prompted without echo. Secret material remains in memory.
State file contains only original manifests, policies and KV version numbers.
--mode migrate performs real password changes; --mode rollback restores BOTH
database passwords and old KV-backed synchronizers, not just Kubernetes values.
"""
import argparse
import base64
import datetime
import getpass
import json
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import time
import uuid
from urllib.parse import quote, unquote, urlsplit

import paramiko
import yaml

HERE = Path(__file__).resolve().parent
NAMES = ('backend-db', 'backend-operator-db')
MOUNT = 'database-backend'
USERS = {'backend-db': 'backend_ro', 'backend-operator-db': 'backend_auth'}


class Migration:
    def __init__(self, args, password):
        self.args, self.password = args, password
        self.clients = {}
        self.state = json.loads(args.state.read_text()) if args.state.exists() else None
        self.probe = 'backend-rotation-probe-gpu446-' + uuid.uuid4().hex[:6]
        self.mutation_started = False
        self.expected_period = 604800

    def ssh(self, which):
        if which not in self.clients:
            hosts = {'master': (self.args.master, 'master1'),
                          'vault': (self.args.vault, 'vault1'),
                          'db': (self.args.db, 'db')}
            hosts.update({f'replica{i}': tuple(item.split('@', 1)[::-1]) for i, item in enumerate(self.args.replica)})
            host, user = hosts[which]
            c = paramiko.SSHClient()
            c.load_system_host_keys()
            c.set_missing_host_key_policy(paramiko.RejectPolicy())
            c.connect(host, username=user, password=self.password, timeout=12,
                      key_filename=str(self.args.db_key) if self.args.db_key and which.startswith('replica') else None,
                      allow_agent=which.startswith('replica'), look_for_keys=which.startswith('replica'))
            self.clients[which] = c
        return self.clients[which]

    def run(self, where, args, data=None, timeout=60):
        command = shlex.join(args)
        if where == 'vault':
            command = 'export VAULT_ADDR=https://172.30.0.81:8200 VAULT_CACERT="$HOME/vault-ca.crt" VAULT_SKIP_VERIFY=false; ' + command
        stdin, stdout, stderr = self.ssh(where).exec_command(command, timeout=timeout)
        if data is not None:
            stdin.write(data)
            stdin.flush()
        stdin.channel.shutdown_write()
        out, err = stdout.read(), stderr.read()
        if stdout.channel.recv_exit_status():
            # CLI errors and SQL errors can carry credentials. Never echo them.
            reasons = [x for x in ('permission denied', 'does not exist', 'no pg_hba.conf entry', 'connection refused',
                                  'timed out', 'not found', 'Forbidden', 'executable file not found',
                                  'cannot execute', 'authentication failed') if x.lower() in err.decode(errors='replace').lower()]
            raise RuntimeError('Remote command failed: ' + where + ' ' + args[0] + '; ' + ','.join(reasons))
        return out

    def v(self, *args, data=None):
        raw = self.run('vault', ['vault', *args], None if data is None else json.dumps(data))
        return json.loads(raw) if raw.lstrip().startswith(b'{') else {}

    def k(self, *args, data=None):
        raw = self.run('master', ['kubectl', *args], data, timeout=300)
        return json.loads(raw) if raw.lstrip().startswith(b'{') else raw.decode()

    def sudo_sql(self, statement):
        # The first stdin line is consumed by sudo; the remainder by this wrapper.
        wrapper = "import sys,json,subprocess; q=json.load(sys.stdin)['sql']; p=subprocess.run(['psql','-X','-q','-A','-t','-v','ON_ERROR_STOP=1','-d','gpuf_data'],input=q,capture_output=True,text=True); sys.stdout.write(p.stdout if p.returncode==0 else ''); sys.exit(p.returncode)"
        return self.run('db', ['sudo', '-k', '-S', '-p', '', '-u', 'postgres',
                              'python3', '-c', wrapper],
                        self.password + '\n' + json.dumps({'sql': statement})).decode().strip()

    @staticmethod
    def manifest(doc):
        return {k: doc[k] for k in ('apiVersion', 'kind', 'spec')} | {'metadata': {
            k: doc['metadata'][k] for k in ('name', 'namespace', 'annotations') if k in doc['metadata']}}

    def kv(self, name, version=None):
        flags = [] if version is None else ['-version=' + str(version)]
        return self.v('kv', 'get', '-format=json', '-mount=devoops', *flags,
                      'onprem/platform/' + name)['data']

    def original(self, name):
        return self.kv(name, self.state['versions'][name])['data']

    @staticmethod
    def password_for(name, values):
        return values['PGPASSWORD'] if name == 'backend-db' else unquote(urlsplit(values['OPERATOR_DATABASE_URL']).password)

    def ensure_probe(self):
        existing = self.k('-n', 'platform', 'get', 'pod', self.probe, '--ignore-not-found=true', '-o', 'json')
        if existing:
            if existing.get('metadata', {}).get('labels', {}).get('gpu446-purpose') != 'db-rotation-verification':
                raise RuntimeError('Probe name is already in use')
        else:
            pod = {'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {'name': self.probe, 'namespace': 'platform',
                   'labels': {'gpu446-purpose': 'db-rotation-verification'}}, 'spec': {'restartPolicy': 'Never',
                   'automountServiceAccountToken': False, 'activeDeadlineSeconds': 3600,
                   'volumes': [{'name': 'tmp', 'emptyDir': {'medium': 'Memory', 'sizeLimit': '8Mi'}}],
                   'containers': [{'name': 'psql', 'image': 'postgres:16', 'command': ['sleep', '3600'],
                     'volumeMounts': [{'name': 'tmp', 'mountPath': '/tmp'}],
                     'resources': {'requests': {'cpu': '50m', 'memory': '64Mi'}, 'limits': {'cpu': '200m', 'memory': '128Mi'}},
                     'securityContext': {'runAsUser': 999, 'runAsNonRoot': True, 'allowPrivilegeEscalation': False,
                                         'readOnlyRootFilesystem': True, 'capabilities': {'drop': ['ALL']}}}]}}
            self.k('create', '-f', '-', data=json.dumps(pod))
        self.k('-n', 'platform', 'wait', '--for=condition=Ready', 'pod/' + self.probe, '--timeout=120s')

    def psql(self, name, password, query, expect_denied=False):
        if '\n' in password or '\r' in password:
            raise RuntimeError('Multiline passwords are not supported by the probe transport')
        argv = ['psql', '-X', '-A', '-t', '-v', 'ON_ERROR_STOP=1',
                'host=172.30.0.49 port=5432 dbname=gpuf_data user=' + USERS[name] + ' sslmode=require connect_timeout=8', '-c', query]
        command = 'IFS= read -r PGPASSWORD; export PGPASSWORD; ' + shlex.join(argv)
        # Return only a status marker on authentication failure, never the password.
        if expect_denied:
            command += ' 2>/tmp/gpu446-auth-error; result=$?; if [ "$result" -ne 0 ] && grep -q "password authentication failed" /tmp/gpu446-auth-error; then echo OLD_PASSWORD_REJECTED; else exit 1; fi'
            # /tmp is mounted as memory for this short-lived probe.
        return self.k('-n', 'platform', 'exec', '-i', self.probe, '--', 'sh', '-c', command, data=password + '\n')

    def check_db(self, name, values, reject_password=None):
        password = self.password_for(name, values)
        query = 'SELECT 1 FROM service_auth.users LIMIT 1' if name == 'backend-operator-db' else 'SELECT 1 FROM data.v_job_status LIMIT 1; SELECT 1 FROM data.v_ui_incident_events LIMIT 1; SELECT 1 FROM data.job_runs LIMIT 1; SELECT 1 FROM data.checkpoints LIMIT 1'
        self.psql(name, password, query)
        if reject_password is not None:
            if 'OLD_PASSWORD_REJECTED' not in self.psql(name, reject_password, 'SELECT 1', expect_denied=True):
                raise RuntimeError('Old credential rejection was inconclusive')

    def hba(self, where, action, rules=None):
        code = (HERE / 'patroni_rotation_hba.py').read_text()
        payload = {'action': action}
        if rules is not None: payload['rules'] = rules
        return json.loads(self.run(where, ['sudo', '-k', '-S', '-p', '', 'python3', '-c', code], self.password + '\n' + json.dumps(payload)))

    def snapshot(self):
        if self.state:
            raise RuntimeError('State file already exists; use status/rollback, not a second migration')
        if self.sudo_sql('SELECT pg_is_in_recovery();') != 'f':
            raise RuntimeError('--db must point at the current PostgreSQL primary')
        mounts = self.v('secrets', 'list', '-format=json')
        if MOUNT + '/' in mounts:
            raise RuntimeError('Dedicated Vault mount already exists; refusing to adopt it')
        if self.sudo_sql("SELECT count(*) FROM pg_roles WHERE rolname='vault_backend_rotator';") != '0':
            raise RuntimeError('Manager DB role already exists; refusing to adopt it')
        if not self.args.single_primary and (len(self.args.replica) != 2 or {r.split('@', 1)[-1] for r in self.args.replica} != {'172.30.0.51', '172.30.0.52'}):
            raise RuntimeError('Both Patroni replicas must be supplied as --replica USER@IP')
        nodes = ['db'] if self.args.single_primary else ['db', 'replica0', 'replica1']
        hba = {where: self.hba(where, 'plan')['missing_rules'] for where in nodes}
        self.ensure_probe()
        state = {'versions': {}, 'syncs': {}, 'policies': {}, 'hba_added': hba, 'phase': 'snapshot',
                 'single_primary': self.args.single_primary,
                 'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat()}
        for name in NAMES:
            before = self.kv(name)
            actual = self.k('-n', 'platform', 'get', 'secret', name, '-o', 'json')
            decoded = {k: base64.b64decode(v).decode() for k, v in actual['data'].items()}
            if decoded != before['data']:
                raise RuntimeError('KV/Secret mismatch before migration: ' + name)
            self.check_db(name, decoded)
            if name == 'backend-operator-db' and urlsplit(decoded['OPERATOR_DATABASE_URL'])._replace(netloc='').geturl() != 'postgresql:/gpuf_data?sslmode=require':
                raise RuntimeError('Unexpected operator DSN options')
            if name == 'backend-operator-db':
                p = urlsplit(decoded['OPERATOR_DATABASE_URL'])
                if p.hostname != '172.30.0.49' or p.port != 5432 or p.username != USERS[name]:
                    raise RuntimeError('Unexpected operator DSN endpoint')
            state['versions'][name] = before['metadata']['version']
            state['syncs'][name] = self.manifest(self.k('-n', 'platform', 'get', 'vaultstaticsecret', name + '-sync', '-o', 'json'))
            state['policies'][name] = self.v('read', '-format=json', 'sys/policies/acl/' + name + '-read')['data']['policy']
        app = self.k('-n', 'argocd', 'get', 'application', 'gpu-backend', '-o', 'json')
        state['ignoreDifferences'] = app['spec'].get('ignoreDifferences', [])
        self.state = state
        self.save()

    def save(self):
        self.args.state.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.args.state, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(self.state, f, indent=2)

    def current_values(self, name):
        c = self.v('read', '-format=json', MOUNT + '/static-creds/' + name)['data']
        if c['username'] != USERS[name] or c['rotation_period'] != self.expected_period:
            raise RuntimeError('Wrong username or rotation period')
        if name == 'backend-db':
            return {'PGPASSWORD': c['password']}
        return {'OPERATOR_DATABASE_URL': 'postgresql://backend_auth:' + quote(c['password'], safe='') + '@172.30.0.49:5432/gpuf_data?sslmode=require'}

    def wait_secrets(self, original=False):
        until = time.monotonic() + 180
        while time.monotonic() < until:
            ready = True
            for name in NAMES:
                print('CHECKING: ' + name, flush=True)
                expected = self.original(name) if original else self.current_values(name)
                actual = self.k('-n', 'platform', 'get', 'secret', name, '-o', 'json')
                ready &= {k: base64.b64decode(v).decode() for k, v in actual['data'].items()} == expected
                kind = 'vaultstaticsecret' if original else 'vaultdynamicsecret'
                sync = self.k('-n', 'platform', 'get', kind, name + '-sync', '-o', 'json')
                for typ in ('Ready', 'SecretSynced'):
                    ready &= any(c.get('type') == typ and c.get('status') == 'True' and
                                 c.get('observedGeneration') == sync['metadata']['generation']
                                 for c in sync.get('status', {}).get('conditions', []))
            if ready:
                return
            time.sleep(5)
        raise RuntimeError('Secret synchronization timed out')

    def wait_rollout(self):
        self.k('-n', 'platform', 'rollout', 'status', 'deployment/backend', '--timeout=240s')
        d = self.k('-n', 'platform', 'get', 'deployment', 'backend', '-o', 'json')
        if d['status'].get('readyReplicas') != 3 or d['status'].get('updatedReplicas') != 3:
            raise RuntimeError('Backend rollout is not healthy')
        return d

    def migrate(self):
        self.snapshot()
        self.mutation_started = True
        self.state['phase'] = 'preparing'; self.save()
        manager_password = secrets.token_urlsafe(40)
        text = (HERE / 'backend-rotation.sql').read_text().replace(":'manager_password'", "'" + manager_password + "'")
        self.sudo_sql(text)
        for where, rules in self.state['hba_added'].items():
            self.hba(where, 'apply', rules)
        time.sleep(12)  # Patroni loop_wait is 10s; reloads propagate without a DB restart.
        # Reject access to any other role, and confirm it cannot read app data.
        privileges = self.sudo_sql("SELECT rolsuper OR rolcreaterole OR rolcreatedb FROM pg_roles WHERE rolname='vault_backend_rotator'; SELECT has_table_privilege('vault_backend_rotator', 'service_auth.users', 'SELECT');")
        if privileges.splitlines() != ['f', 'f']:
            raise RuntimeError('Manager DB privileges are too broad')
        remote = '/tmp/gpu446-backend-rotation.py'
        sftp = self.ssh('vault').open_sftp()
        with sftp.file(remote, 'w') as f:
            f.write((HERE / 'backend_rotation.py').read_bytes())
        sftp.chmod(remote, 0o600); sftp.close()
        # Orphan existing Secret objects; only one controller writes each target.
        for name in NAMES:
            self.k('-n', 'platform', 'delete', 'vaultstaticsecret', name + '-sync', '--cascade=orphan', '--wait=true')
        self.state['phase'] = 'switching'; self.save()
        # This call creates the two static roles and immediately rotates both.
        self.run('vault', ['python3', remote, '--apply', '--manager-password-stdin'], json.dumps({'manager_password': manager_password}))
        ignore = list(self.state['ignoreDifferences']) + [{'group': 'apps', 'kind': 'Deployment', 'name': 'backend', 'namespace': 'platform', 'jsonPointers': ['/spec/template/metadata/annotations/vso.secrets.hashicorp.com~1restartedAt']}]
        self.k('-n', 'argocd', 'patch', 'application', 'gpu-backend', '--type=merge', '-p', json.dumps({'spec': {'ignoreDifferences': ignore}}))
        for name in NAMES:
            manifest = subprocess.check_output(['kubectl', 'kustomize', str(self.args.gitops / 'onprem/platform/vault' / name)], text=True)
            self.k('apply', '-f', '-', data=manifest)
        self.wait_secrets()
        # Initial reconcile may not trigger a restart; explicitly restart after BOTH syncs.
        self.k('-n', 'platform', 'rollout', 'restart', 'deployment/backend')
        self.wait_rollout()
        for name in NAMES:
            self.check_db(name, self.current_values(name), self.password_for(name, self.original(name)))
        self.state['phase'] = 'awaiting-browser-login'; self.save()
        print('MIGRATED: both Secrets match Vault; DB reads succeed; old passwords rejected; Backend 3/3 Ready.', flush=True)

    def rotate_test(self, name):
        before = self.current_values(name)
        d = self.k('-n', 'platform', 'get', 'deployment', 'backend', '-o', 'json')
        generation = d['metadata']['generation']
        self.mutation_started = True
        self.v('write', '-force', '-format=json', MOUNT + '/rotate-role/' + name)
        # CE has no event subscription. A manual early rotation must explicitly
        # reconcile the VDS; the weekly scheduler normally follows the static TTL.
        self.k('-n', 'platform', 'patch', 'vaultdynamicsecret', name + '-sync', '--type=merge',
               '-p', json.dumps({'spec': {'refreshAfter': '31s'}}))
        self.wait_secrets()
        until = time.monotonic() + 120
        while time.monotonic() < until:
            d = self.k('-n', 'platform', 'get', 'deployment', 'backend', '-o', 'json')
            if d['metadata']['generation'] > generation:
                break
            time.sleep(4)
        else:
            raise RuntimeError('VSO did not automatically restart Backend')
        self.wait_rollout()
        self.check_db(name, self.current_values(name), self.password_for(name, before))
        self.k('-n', 'platform', 'patch', 'vaultdynamicsecret', name + '-sync', '--type=merge',
               '-p', json.dumps({'spec': {'refreshAfter': '30s'}}))
        print('MANUAL_ROTATION_VERIFIED: ' + name + '; explicit VDS resync, VSO restart; Backend 3/3 Ready; previous password rejected.', flush=True)

    def set_period(self, period):
        for name in NAMES:
            role = self.v('read', '-format=json', f'{MOUNT}/static-roles/{name}')['data']
            if role.get('username') != USERS[name] or role.get('db_name') != 'backend':
                raise RuntimeError('Role identity differs')
            payload = {k: role[k] for k in ('username', 'db_name', 'rotation_statements')}
            payload['rotation_period'] = period
            self.v('write', '-format=json', f'{MOUNT}/static-roles/{name}', '-', data=payload)
        self.expected_period = period

    def scheduled_test(self):
        # Temporary accelerated period, then restore seven days even on failure.
        # No VDS spec edits or forced rotations occur during the measured cycle.
        self.mutation_started = True
        try:
            self.set_period(120)
            for name in NAMES:
                self.k('-n', 'platform', 'patch', 'vaultdynamicsecret', name + '-sync', '--type=merge',
                       '-p', json.dumps({'spec': {'refreshAfter': '32s'}}))
            self.wait_secrets()
            self.wait_rollout()
            baseline = {name: self.current_values(name) for name in NAMES}
            d = self.k('-n', 'platform', 'get', 'deploy', 'backend', '-o', 'json')
            generation = d['metadata']['generation']
            print('SCHEDULED_TEST_BASELINE: both roles period=120s, both Secrets synchronized; waiting for native scheduled rotation.', flush=True)
            until = time.monotonic() + 210
            while time.monotonic() < until:
                changed = {name: self.current_values(name) != baseline[name] for name in NAMES}
                print('SCHEDULED_ROTATION_PROGRESS', json.dumps(changed), flush=True)
                if all(changed.values()): break
                time.sleep(10)
            else:
                raise RuntimeError('Native scheduled rotation was not observed')
            # Stop the accelerated schedule before waiting for the rolling restart.
            self.set_period(604800)
            self.wait_secrets()
            restart_deadline = time.monotonic() + 60
            while time.monotonic() < restart_deadline:
                d = self.k('-n', 'platform', 'get', 'deploy', 'backend', '-o', 'json')
                if d['metadata']['generation'] > generation: break
                time.sleep(2)
            d = self.wait_rollout()
            if d['metadata']['generation'] <= generation:
                raise RuntimeError('No automatic VSO restart after scheduled rotation')
            for name in NAMES:
                self.check_db(name, self.current_values(name), self.password_for(name, baseline[name]))
            self.state['scheduled_rotation_verified'] = True
            self.state['scheduled_test_period_seconds'] = 120
            self.state['phase'] = 'awaiting-browser-login'; self.save()
            print('SCHEDULED_ROTATION_VERIFIED: both roles rotated by Vault scheduler; both Secrets synchronized; automatic VSO restart; Backend 3/3 Ready; previous passwords rejected; final period=604800.', flush=True)
        finally:
            self.set_period(604800)
            for name in NAMES:
                self.k('-n', 'platform', 'patch', 'vaultdynamicsecret', name + '-sync', '--type=merge',
                       '-p', json.dumps({'spec': {'refreshAfter': '30s'}}))
            self.wait_secrets()
            self.wait_rollout()

    def rollback(self):
        if not self.state:
            raise RuntimeError('No recovery state')
        mounts = self.v('secrets', 'list', '-format=json')
        if MOUNT + '/' in mounts:
            # Stop only our two schedules; never disable a shared engine wholesale.
            for name in NAMES:
                self.v('delete', f'{MOUNT}/static-roles/{name}')
        for name in NAMES:
            self.k('-n', 'platform', 'delete', 'vaultdynamicsecret', name + '-sync', '--ignore-not-found=true', '--cascade=orphan')
        statements = []
        for name in NAMES:
            password = self.password_for(name, self.original(name)).replace("'", "''")
            statements.append("ALTER ROLE " + USERS[name] + " PASSWORD '" + password + "';")
        self.sudo_sql('BEGIN;\n' + '\n'.join(statements) + '\nCOMMIT;')
        for name in NAMES:
            self.v('write', '-format=json', 'sys/policies/acl/' + name + '-read', '-', data={'policy': self.state['policies'][name]})
            self.k('apply', '-f', '-', data=json.dumps(self.state['syncs'][name]))
            if self.state['syncs'][name]['spec']['destination']['create']:
                restored = self.k('-n', 'platform', 'get', 'vaultstaticsecret', name + '-sync', '-o', 'json')
                secret = self.k('-n', 'platform', 'get', 'secret', name, '-o', 'json')
                owners = secret['metadata'].get('ownerReferences', [])
                if any(o.get('name') != name + '-sync' or o.get('kind') not in ('VaultStaticSecret', 'VaultDynamicSecret') for o in owners):
                    raise RuntimeError('Refusing to take over a Secret owned by another resource')
                owner = {'apiVersion': restored['apiVersion'], 'kind': 'VaultStaticSecret', 'name': name + '-sync',
                         'uid': restored['metadata']['uid'], 'controller': True, 'blockOwnerDeletion': True}
                self.k('-n', 'platform', 'patch', 'secret', name, '--type=merge', '-p', json.dumps({'metadata': {'ownerReferences': [owner]}}))
        self.wait_secrets(original=True)
        self.k('-n', 'platform', 'rollout', 'restart', 'deployment/backend')
        self.wait_rollout()
        for name in NAMES:
            self.check_db(name, self.original(name))
        self.k('-n', 'argocd', 'patch', 'application', 'gpu-backend', '--type=merge', '-p', json.dumps({'spec': {'ignoreDifferences': self.state['ignoreDifferences']}}))
        self.state['phase'] = 'rolled-back'; self.save()
        for where, rules in self.state['hba_added'].items():
            self.hba(where, 'remove', rules)
        print('ROLLED_BACK: database passwords, original policies, KV synchronizers and Backend restored.', flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode', choices=['check-current', 'migrate', 'rotate-test', 'scheduled-test', 'rollback', 'status'], default='status')
    p.add_argument('--target', choices=NAMES)
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--gitops', type=Path, required=True)
    p.add_argument('--master', default='172.30.0.11')
    p.add_argument('--vault', default='172.30.0.81')
    p.add_argument('--db', default='172.30.0.50')
    p.add_argument('--replica', action='append', default=[], help='SSH USER@IP for each of .51 and .52')
    p.add_argument('--db-key', type=Path, help='Approved SSH private key for replicas; never copied to servers')
    p.add_argument('--single-primary', action='store_true', help='Explicit staged rollout: add HBA only on current db1. Rotation after failover remains unverified/unsupported until replica HBA is extended.')
    a = p.parse_args()
    if a.mode == 'rotate-test' and not a.target:
        p.error('--target is required')
    m = Migration(a, getpass.getpass('SSH/sudo password: '))
    try:
        if a.mode == 'check-current':
            m.ensure_probe()
            for name in NAMES:
                print('CHECKING_CURRENT: ' + name, flush=True)
                actual = m.k('-n', 'platform', 'get', 'secret', name, '-o', 'json')
                values = {k: base64.b64decode(v).decode() for k, v in actual['data'].items()}
                if values != m.kv(name)['data']: raise RuntimeError('KV/Secret mismatch')
                m.check_db(name, values)
                manifest = subprocess.check_output(['kubectl', 'kustomize', str(a.gitops / 'onprem/platform/vault' / name)], text=True)
                m.k('apply', '--dry-run=server', '-f', '-', data=manifest)
                print('CURRENT_DB_VERIFIED: ' + name + '; KV=Secret, DB query succeeds; candidate server dry-run passed.', flush=True)
        elif a.mode == 'migrate': m.migrate()
        elif a.mode == 'rotate-test': m.ensure_probe(); m.rotate_test(a.target)
        elif a.mode == 'scheduled-test': m.ensure_probe(); m.scheduled_test()
        elif a.mode == 'rollback': m.ensure_probe(); m.rollback()
        else:
            for name in NAMES:
                c = m.v('read', '-format=json', MOUNT + '/static-creds/' + name)['data']
                print(name, json.dumps({k: c.get(k) for k in ('username', 'rotation_period', 'ttl', 'last_vault_rotation')}))
    except (Exception, KeyboardInterrupt) as exc:
        message = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        print('Operation failed: ' + message + '; no raw secret error output was retained.', flush=True)
        if a.mode in ('migrate', 'rotate-test', 'scheduled-test') and m.state and m.mutation_started:
            try: m.rollback()
            except Exception:
                print('Automatic rollback could not finish. Use the recovery state and runbook immediately.', flush=True)
        return 1
    finally:
        if a.mode in ('check-current', 'migrate', 'rotate-test', 'scheduled-test', 'rollback') and 'master' in m.clients:
            try: m.k('-n', 'platform', 'delete', 'pod', m.probe, '--ignore-not-found=true', '--wait=false')
            except Exception: print('Probe cleanup needs attention: ' + m.probe, flush=True)
        for c in m.clients.values(): c.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
