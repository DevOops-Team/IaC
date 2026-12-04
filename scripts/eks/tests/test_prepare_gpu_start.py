"""증설 전 자격증명 검사에서 옛 endpoint·다른 신원·외부 exec를 거부한다."""
import base64
import copy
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


class RecoveryRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.reader = ready.Readiness("devoops", "us-east-2", "123456789012", "manager")
        self.reader.stop_tokens = {"eks-a": "fixture-token"}
        self.reader.stop_servers = {"eks-a": "https://current-a.example"}
        self.deployment = {"spec": {"selector": {"matchLabels": {"app": "recovery-controller"}}}}
        self.pods = [{"metadata": {"name": f"recovery-{i}"}, "status": {
            "phase": "Running", "containerStatuses": [{"ready": True}]}} for i in range(3)]
        self.config = {"worker_stop_input": {"enabled": True, "workers": {
            "eks-a": {"server": "https://current-a.example"},
            "eks-b": {"server": "https://unused-old-b.example"}}}}

    def run_check(self, configs=None, tokens=None):
        configs = configs or {}
        tokens = tokens or {}
        def command(args):
            self.assertEqual(args[args.index("--") + 1], "cat")
            pod = args[args.index("exec") + 1]
            path = args[-1]
            if path.endswith("/token"):
                return tokens.get(pod, "fixture-token")
            self.assertEqual(path, "/etc/recovery/config.json")
            value = configs.get(pod, self.config)
            return value if isinstance(value, str) else json.dumps(value)
        with patch.object(self.reader, "k", return_value={"items": self.pods}), \
                patch.object(self.reader, "command", side_effect=command) as calls:
            self.reader.recovery_pods(self.deployment, 3)
            return calls

    def test_all_three_ready_pods_checked_and_absent_cluster_ignored(self):
        calls = self.run_check()
        self.assertEqual(calls.call_count, 6)
        self.assertEqual({c.args[0][c.args[0].index("exec") + 1] for c in calls.call_args_list},
                         {"recovery-0", "recovery-1", "recovery-2"})

    def test_one_old_rendered_endpoint_blocks_even_with_fresh_mounted_tokens(self):
        for pod in self.pods:
            stale = copy.deepcopy(self.config)
            stale["worker_stop_input"]["workers"]["eks-a"]["server"] = "https://old.example"
            with self.subTest(pod=pod["metadata"]["name"]), self.assertRaisesRegex(ValueError, "롤아웃"):
                self.run_check({pod["metadata"]["name"]: stale})

    def test_each_selected_worker_checked_in_all_pods(self):
        self.reader.stop_servers.update({"eks-b": "https://current-b.example", "eks-c": "https://current-c.example"})
        self.config["worker_stop_input"]["workers"].update({
            alias: {"server": endpoint} for alias, endpoint in self.reader.stop_servers.items()})
        self.run_check()
        stale = copy.deepcopy(self.config)
        stale["worker_stop_input"]["workers"]["eks-c"]["server"] = "https://old-c.example"
        with self.assertRaisesRegex(ValueError, "eks-c"):
            self.run_check({"recovery-2": stale})

    def test_missing_disabled_malformed_and_wrong_shape_fail_without_payload(self):
        for bad in ({}, {"worker_stop_input": {"enabled": False}},
                    {"worker_stop_input": {"enabled": True, "workers": {}}},
                    {"worker_stop_input": {"enabled": True, "workers": []}},
                    [], 'private-token-value invalid json'):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError) as error:
                    self.run_check({"recovery-1": bad})
                self.assertNotIn("private-token-value", str(error.exception))

    def test_terminating_and_unready_pods_cannot_satisfy_replicas(self):
        for mode in ("terminating", "unready"):
            self.setUp()
            if mode == "terminating":self.pods[2]["metadata"]["deletionTimestamp"] = "now"
            else:self.pods[2]["status"]["containerStatuses"][0]["ready"] = False
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "Ready"):
                self.run_check()

    def test_stale_mounted_token_and_exec_failure_block(self):
        with self.assertRaisesRegex(ValueError, "토큰"):
            self.run_check(tokens={"recovery-2": "old-token"})
        with patch.object(self.reader, "k", return_value={"items": self.pods}), \
                patch.object(self.reader, "command", side_effect=ValueError("GPU 준비 검사 실패: kubectl")):
            with self.assertRaises(ValueError):
                self.reader.recovery_pods(self.deployment, 3)


if __name__ == "__main__":
    unittest.main()
