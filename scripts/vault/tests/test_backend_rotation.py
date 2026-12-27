import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('rotation', Path(__file__).parents[1] / 'backend_rotation.py')
r = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(r)


class BackendRotationTests(unittest.TestCase):
    def test_only_two_roles_and_seven_day_period(self):
        self.assertEqual(r.TARGETS, {'backend-db': 'backend_ro', 'backend-operator-db': 'backend_auth'})
        self.assertEqual(r.PERIOD, 7 * 24 * 3600)
        for name in r.TARGETS:
            self.assertEqual(r.role_spec(name)['rotation_period'], 604800)

    def test_acl_cannot_read_other_roles_or_rotate_passwords(self):
        for name in r.TARGETS:
            self.assertEqual(r.acl(name), f'path "database-backend/static-creds/{name}" {{\n  capabilities = ["read"]\n}}\n')
        with self.assertRaises(ValueError):
            r.acl('postgres')

    def test_reconfigure_does_not_rotate_existing_roles(self):
        calls = []
        def fake(*args, **kwargs):
            calls.append(args)
            if args[:2] == ('secrets', 'list'):
                return {r.MOUNT + '/': {'type': 'database'}}
            if args[-1].endswith('/config/backend'):
                return {'data': {'allowed_roles': sorted(r.TARGETS), 'password_policy': 'backend-db-rotation',
                                 'connection_details': {'username': 'vault_backend_rotator',
                                 'connection_url': 'postgresql://{{username}}:{{password}}@172.30.0.49:5432/gpuf_data?sslmode=require'}}}
            if '/static-roles/' in args[-1]:
                return {'data': r.role_spec(args[-1].split('/')[-1])}
            return {}
        with patch.object(r, 'vault', side_effect=fake), patch.object(r, 'status', return_value={}):
            r.configure()
        self.assertFalse(any(a[0] == 'write' and '/static-roles/' in a[-1] for a in calls))

    def test_refuses_role_drift(self):
        bad = dict(r.role_spec('backend-db'), username='postgres')
        with self.assertRaises(r.VaultError):
            r.check_role('backend-db', bad)

    def test_cli_errors_do_not_expose_secrets(self):
        class Failed:
            returncode = 1
            stderr = 'postgresql://user:DO_NOT_PRINT@db error'
            stdout = ''
        with patch.object(r.subprocess, 'run', return_value=Failed()):
            with self.assertRaises(r.VaultError) as error:
                r.vault('read', '-format=json', 'database-backend/static-creds/backend-db')
        self.assertNotIn('DO_NOT_PRINT', str(error.exception))


if __name__ == '__main__':
    unittest.main()
