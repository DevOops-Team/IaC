import importlib.util
from pathlib import Path
import tempfile
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location('migration', Path(__file__).parents[1] / 'migrate_backend_rotation.py')
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)


class MigrationSafetyTests(unittest.TestCase):
    def test_repeated_migration_does_not_rollback_running_service(self):
        obj = Mock(state={'phase': 'awaiting-browser-login'}, mutation_started=False, clients={})
        obj.migrate.side_effect = RuntimeError('State file already exists')
        with patch.object(m, 'Migration', return_value=obj), patch.object(m.getpass, 'getpass', return_value='not-a-real-password'), patch.object(sys, 'argv', ['tool', '--mode', 'migrate', '--state', '/unused', '--gitops', '/unused']):
            self.assertEqual(m.main(), 1)
        obj.rollback.assert_not_called()

    def test_failure_after_mutation_attempts_recovery(self):
        obj = Mock(state={'phase': 'switching'}, mutation_started=True, clients={})
        obj.migrate.side_effect = RuntimeError('Secret synchronization timed out')
        with patch.object(m, 'Migration', return_value=obj), patch.object(m.getpass, 'getpass', return_value='not-a-real-password'), patch.object(sys, 'argv', ['tool', '--mode', 'migrate', '--state', '/unused', '--gitops', '/unused']):
            self.assertEqual(m.main(), 1)
        obj.rollback.assert_called_once()

    def test_probe_never_receives_password_in_argv(self):
        with tempfile.TemporaryDirectory() as temp:
            obj = m.Migration(SimpleNamespace(state=Path(temp) / 'state.json'), 'ssh-placeholder')
            obj.k = Mock(return_value='1\n')
            obj.psql('backend-db', 'probe-secret-placeholder', 'SELECT 1')
            args, kwargs = obj.k.call_args
            self.assertNotIn('probe-secret-placeholder', ' '.join(args))
            self.assertEqual(kwargs['data'], 'probe-secret-placeholder\n')

    def test_probe_rejects_multiline_transport_before_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            obj = m.Migration(SimpleNamespace(state=Path(temp) / 'state.json'), 'ssh-placeholder')
            obj.k = Mock()
            with self.assertRaises(RuntimeError):
                obj.psql('backend-db', 'first\nsecond', 'SELECT 1')
            obj.k.assert_not_called()

    def test_accelerated_test_restores_seven_days_on_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            obj = m.Migration(SimpleNamespace(state=Path(temp) / 'state.json'), 'ssh-placeholder')
            obj.set_period = Mock()
            obj.k = Mock()
            obj.wait_secrets = Mock(side_effect=RuntimeError('fixture sync failure'))
            with self.assertRaises(RuntimeError):
                obj.scheduled_test()
            self.assertEqual([c.args[0] for c in obj.set_period.call_args_list], [120, 604800])


if __name__ == '__main__':
    unittest.main()
