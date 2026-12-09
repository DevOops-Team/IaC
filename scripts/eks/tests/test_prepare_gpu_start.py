"""증설 전 자격증명 검사에서 옛 endpoint·다른 신원·외부 exec를 거부한다."""
import base64
import copy
import importlib.util
import json
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("ready", Path(__file__).resolve().parents[1] / "prepare_gpu_start.py")
ready = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ready)


def b64(value):
    return base64.b64encode(value.encode()).decode()


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.reader = ready.Readiness("devoops", "us-east-2", "123456789012", "manager")
        self.cluster = {"endpoint": "https://new.example", "certificateAuthority": {"data": b64("public-ca")}}
        self.config = {"clusters": [{"cluster": {"server": "https://new.example", "certificate-authority-data": b64("public-ca")}}],
                       "users": [{"user": {"token": "fixture-token"}}]}

    def credential(self, identity="expected"):
        secret = {"data": {"kubeconfig": b64(json.dumps(self.config))}}
        with tempfile.TemporaryDirectory() as temp, patch.object(self.reader, "get", return_value=secret), \
                patch.object(self.reader, "k", return_value={"status": {"userInfo": {"username": identity}}}) as live:
            result = self.reader.credential(temp, "eks-a", self.cluster, "eks-a-kubeconfig", "kueue-system", "expected")
            return json.loads(result.read_text()), live.call_count

    def test_current_endpoint_ca_and_identity_accept_token_only(self):
        config, calls = self.credential()
        self.assertEqual(config["users"][0]["user"], {"token": "fixture-token"})
        self.assertEqual(calls, 1)

    def test_old_endpoint_wrong_ca_and_external_exec_are_rejected(self):
        for case in ("endpoint", "ca", "exec"):
            self.setUp()
            if case == "endpoint":self.config["clusters"][0]["cluster"]["server"] = "https://old.example"
            if case == "ca":self.config["clusters"][0]["cluster"]["certificate-authority-data"] = b64("old-ca")
            if case == "exec":self.config["users"][0]["user"] = {"exec": {"command": "foreign"}}
            with self.subTest(case=case), self.assertRaises(ValueError):self.credential()

    def test_wrong_service_account_is_rejected(self):
        with self.assertRaises(ValueError):self.credential("another-namespace:default")

    def test_raw_self_review_has_no_incompatible_output_flag(self):
        with patch.object(self.reader, "command", return_value='{"status": {"allowed": true}}') as command:
            self.assertTrue(self.reader.access("worker", "list", "pods", namespace="training"))
            args = command.call_args.args[0]
            self.assertNotIn("-o", args)
            self.assertIn("--raw=/apis/authorization.k8s.io/v1/selfsubjectaccessreviews", args)


class RecoveryRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.reader = ready.Readiness("devoops", "us-east-2", "123456789012", "manager")
        self.reader.stop_tokens = {"eks-a": "fixture-token"}
        self.reader.stop_servers = {"eks-a": "https://current-a.example"}
        self.reader.stop_ca = {"eks-a": "public-ca"}
        self.deployment = {"spec": {"selector": {"matchLabels": {"app": "recovery-controller"}}}}
        self.pods = [{"metadata": {"name": f"recovery-{i}"}, "status": {
            "phase": "Running", "containerStatuses": [{"ready": True}]}} for i in range(3)]
        self.result = {"eks-a": {"server": "https://current-a.example",
            "token": hashlib.sha256(b"fixture-token").hexdigest(),
            "ca": hashlib.sha256(b"public-ca").hexdigest(), "statuses": [200, 200, 404]}}

    def run_check(self, results=None):
        def command(args):
            self.assertEqual(args[args.index("--") + 1], "python")
            self.assertIn("api._credentials(alias)", args[args.index("-c", args.index("--")) + 1])
            pod = args[args.index("exec") + 1]
            return json.dumps((results or {}).get(pod, self.result))
        with patch.object(self.reader, "k", return_value={"items": self.pods}), \
                patch.object(self.reader, "command", side_effect=command) as calls:
            self.reader.recovery_pods(self.deployment, 3)
            return calls

    def test_all_three_ready_pods_use_actual_dynamic_loader_and_api(self):
        self.assertEqual(self.run_check().call_count, 3)

    def test_old_address_ca_token_or_failed_http_in_one_pod_blocks(self):
        for key, value in [("server", "https://old.example"), ("token", "old-hash"),
                           ("ca", "old-hash"), ("statuses", [200, 403, 404])]:
            result = copy.deepcopy(self.result)
            result["eks-a"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.run_check({"recovery-2": result})

    def test_missing_results_and_exec_failure_block(self):
        with self.assertRaises(ValueError): self.run_check({"recovery-2": {}})
        with patch.object(self.reader, "k", return_value={"items": self.pods}), \
                patch.object(self.reader, "command", side_effect=ValueError("exec failure")):
            with self.assertRaises(ValueError): self.reader.recovery_pods(self.deployment, 3)

    def test_terminating_and_unready_pods_cannot_satisfy_replicas(self):
        for mode in ("terminating", "unready"):
            self.setUp()
            if mode == "terminating": self.pods[2]["metadata"]["deletionTimestamp"] = "now"
            else: self.pods[2]["status"]["containerStatuses"][0]["ready"] = False
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "Ready"): self.run_check()


if __name__ == "__main__":
    unittest.main()
