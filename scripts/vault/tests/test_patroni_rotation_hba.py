import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location('hba', Path(__file__).parents[1] / 'patroni_rotation_hba.py')
h = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(h)


class HbaTests(unittest.TestCase):
    def test_only_three_vault_hosts_and_manager_role(self):
        self.assertEqual(h.RULES, [f'hostssl gpuf_data vault_backend_rotator 172.30.0.{n}/32 scram-sha-256' for n in (81, 82, 83)])

    def test_preserves_other_rules_and_is_idempotent(self):
        original = ['local all postgres peer', 'hostssl replication replicator 172.30.0.51/32 scram-sha-256']
        applied = h.transform(original, 'apply')
        self.assertEqual(applied[:2], original)
        self.assertEqual(h.transform(applied, 'apply'), applied)
        self.assertEqual(h.transform(applied, 'remove'), original)

    def test_rollback_preserves_preexisting_manager_rules(self):
        original = ['local all postgres peer', h.RULES[0]]
        added = h.RULES[1:]
        applied = h.transform(original, 'apply', added)
        self.assertEqual(h.transform(applied, 'remove', added), original)

    def test_cannot_open_network_or_change_existing_access(self):
        with self.assertRaises(ValueError):
            h.transform([], 'apply', ['host all all 0.0.0.0/0 trust'])


if __name__ == '__main__':
    unittest.main()
