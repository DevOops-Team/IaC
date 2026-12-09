import importlib.util
from pathlib import Path
import unittest
import copy
import contextlib
import io
import json
import subprocess
import sys
import tempfile
from unittest.mock import patch
import yaml

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("dns_upstreams", ROOT / "scripts/dns/configure-upstreams.py")
dns = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dns)
UPSTREAMS = ["1.1.1.1", "8.8.8.8"]
PREFIX = "vault.devoops.internal:53 {\n errors\n forward . 172.30.0.1\n}\n"


def core(local=False, target="/etc/resolv.conf"):
    bind = " bind 169.254.25.10\n" if local else ""
    options = " {\n  prefer_udp\n }" if not local else ""
    return PREFIX + ".:53 {\n errors\n reload\n loop\n" + bind + " forward . " + target + options + "\n cache 30\n}\n"


class UpstreamsTests(unittest.TestCase):
    def test_preserves_conditional_zone_and_forward_options(self):
        for local in (False, True):
            before = core(local)
            after = dns.desired(before, UPSTREAMS, "169.254.25.10", local)
            self.assertTrue(after.startswith(PREFIX))
            self.assertEqual(after.replace("1.1.1.1 8.8.8.8", "/etc/resolv.conf"), before)
            self.assertEqual(dns.desired(after, UPSTREAMS, "169.254.25.10", local), after)

    def test_does_not_change_cluster_or_reverse_zones(self):
        prefix = "cluster.local:53 {\n forward . 10.233.0.3 {\n  force_tcp\n }\n}\n"
        original = prefix + core(True)
        result = dns.desired(original, UPSTREAMS, "169.254.25.10", True)
        self.assertTrue(result.startswith(prefix + PREFIX))

    def test_rejects_self_loop_and_invalid_upstream(self):
        for value in [[], ["1.1.1.1", "1.1.1.1"], ["127.0.0.53"], ["169.254.25.10"], ["10.233.0.3"], ["::1"], ["0.0.0.0"], ["dns.example.com"]]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                dns.validate_upstreams(value, "169.254.25.10", "10.233.0.3")

    def test_rejects_ambiguous_or_foreign_configuration(self):
        for original in [core(True) + core(True), core(True).replace(" loop\n", ""), core(True).replace(" reload\n", ""), core(True).replace("169.254.25.10", "169.254.25.11"), core(True, "192.0.2.53"), core(True).replace(" cache 30", " forward . /etc/resolv.conf\n cache 30"), core(True)[:-2]]:
            with self.subTest(original=original), self.assertRaises(ValueError):
                dns.desired(original, UPSTREAMS, "169.254.25.10", True)

    def test_inventory_uses_supported_upstream_and_preserves_vault(self):
        path = ROOT / "ansible/inventory/onprem/group_vars/k8s_cluster/k8s_cluster.yml"
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.assertTrue(cfg["enable_nodelocaldns"])
        dns.validate_upstreams(cfg["upstream_dns_servers"], cfg["nodelocaldns_ip"], "10.233.0.3")
        for key in ["coredns_external_zones", "nodelocaldns_external_zones"]:
            zone = next(z for z in cfg[key] if z["zones"] == ["vault.devoops.internal:53"])
            self.assertEqual(zone["nameservers"], ["172.30.0.1"])
        self.assertEqual(cfg["kube_proxy_mode"], "ipvs")
        self.assertEqual(cfg["kube_service_addresses"], "10.233.0.0/18")


    def run_cli(self, directory, mode, documents, api="https://172.30.0.120:6443"):
        writes = []
        def command(args, **kwargs):
            if "config" in args:
                result = {"clusters": [{"cluster": {"server": api}}]}
            elif "get" in args:
                result = documents[args[args.index("configmap") + 1]]
            else:
                name = args[args.index("configmap") + 1]
                changes = json.loads(args[args.index("--patch") + 1])
                writes.append((name, changes))
                result = {}
            return subprocess.CompletedProcess(args, 0, json.dumps(result), "")
        argv = ["configure-upstreams.py", mode, "--context", "manager", "--expected-api", "https://172.30.0.120:6443", "--upstream", *UPSTREAMS, "--backup-dir", str(directory)]
        with patch.object(sys, "argv", argv), patch.object(dns.subprocess, "run", side_effect=command), contextlib.redirect_stdout(io.StringIO()):
            dns.main()
        return writes

    def documents(self):
        return {name: {"metadata": {"resourceVersion": "42"}, "data": {"Corefile": core(name == "nodelocaldns")}} for name in ["coredns", "nodelocaldns"]}

    def test_plan_does_not_write_and_apply_uses_cas_with_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            docs = self.documents()
            self.assertEqual(self.run_cli(directory, "plan", docs), [])
            self.assertEqual(list(Path(directory).iterdir()), [])
            writes = self.run_cli(directory, "apply", docs)
            self.assertEqual(len(writes), 2)
            for name, changes in writes:
                self.assertEqual(changes[0], {"op": "test", "path": "/metadata/resourceVersion", "value": "42"})
                self.assertEqual(changes[1]["value"], docs[name]["data"]["Corefile"])
                saved = json.loads((Path(directory) / (name + ".json")).read_text())
                self.assertEqual(saved["before"], docs[name]["data"]["Corefile"])
                self.assertEqual(saved["after"], changes[2]["value"])

    def test_rejects_wrong_cluster_and_preflights_both_configmaps(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                self.run_cli(directory, "apply", self.documents(), api="https://other:6443")
            docs = self.documents()
            docs["nodelocaldns"]["data"]["Corefile"] = core(True, "192.0.2.53")
            with self.assertRaises(ValueError):
                self.run_cli(directory, "apply", docs)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_rollback_refuses_another_operators_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            docs = self.documents()
            self.run_cli(directory, "apply", docs)
            changed = copy.deepcopy(docs)
            for name in changed:
                changed[name]["data"]["Corefile"] = dns.desired(docs[name]["data"]["Corefile"], UPSTREAMS, "169.254.25.10", name == "nodelocaldns")
            self.assertEqual(len(self.run_cli(directory, "rollback", changed)), 2)
            changed["nodelocaldns"]["data"]["Corefile"] += "# another operator\n"
            with self.assertRaises(ValueError):
                self.run_cli(directory, "rollback", changed)


if __name__ == "__main__":
    unittest.main()
