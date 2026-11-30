import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('vault_dns', Path(__file__).parents[1] / 'configure-vault-dns.py')
dns = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dns)

class VaultDnsTests(unittest.TestCase):
    def test_preserves_root_zone_and_is_idempotent(self):
        for local in [False, True]:
            original = '.:53 {\n reload\n bind 169.254.25.10\n forward . 8.8.8.8\n}\n'
            result = dns.desired(original, local)
            self.assertTrue(result.endswith(original))
            self.assertEqual(dns.desired(result, local), result)
            self.assertIn('forward . 172.30.0.1', result)

    def test_rejects_existing_foreign_zone(self):
        with self.assertRaises(ValueError):
            dns.desired('vault.devoops.internal:53 { forward . 1.1.1.1 }', False)

    def test_rejects_missing_reload_or_local_bind(self):
        for corefile, local in [('.:53 { forward . 8.8.8.8 }', False), ('.:53 { reload }', True)]:
            with self.assertRaises(ValueError):
                dns.desired(corefile, local)

if __name__ == '__main__':
    unittest.main()
