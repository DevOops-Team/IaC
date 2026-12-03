"""증설 전 자격증명 검사에서 옛 endpoint·다른 신원·외부 exec를 거부한다."""
import base64
import importlib.util
import json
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



if __name__ == "__main__":
    unittest.main()
