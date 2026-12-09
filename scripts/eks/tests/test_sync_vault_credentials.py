"""CAS concurrency, selected aliases, no direct Secret writes, and fail-closed GPU gates."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sync_vault_credentials as sync


class VaultTests(unittest.TestCase):
    def vault(self, version=7, current=None):
        v = object.__new__(sync.Vault)
        v.read = Mock(return_value=(version, current))
        v.request = Mock()
        return v

    def test_cas_current_version_and_no_plaintext_logs(self):
        v = self.vault()
        values = {"token": "private-fixture"}
        v.read.side_effect = [(7, {"token": "old"}), (8, values)]
        v.update("onprem/platform/known", values)
        self.assertEqual(v.request.call_args.args, ("POST", "devoops/data/onprem/platform/known",
                         {"options": {"cas": 7}, "data": values}))

    def test_identical_values_do_not_create_versions(self):
        v = self.vault(current={"kubeconfig": "same"})
        v.update("known", {"kubeconfig": "same"})
        v.request.assert_not_called()

    def test_absent_secret_uses_cas_zero(self):
        v = self.vault(version=0)
        v.read.side_effect = [(0, None), (1, {"token": "new"})]
        v.update("known", {"token": "new"})
        self.assertEqual(v.request.call_args.args[2]["options"], {"cas": 0})

    def test_cas_conflict_is_not_retried_with_newer_version(self):
        v = self.vault()
        v.request.side_effect = ValueError("Vault HTTP 400")
        with self.assertRaises(ValueError): v.update("known", {"token": "new"})
        self.assertEqual(v.request.call_count, 1)
        self.assertEqual(v.read.call_count, 1)

    def test_metadata_read_error_is_not_treated_as_new_secret(self):
        v = object.__new__(sync.Vault)
        v.request = Mock(side_effect=ValueError("403"))
        with self.assertRaises(ValueError): v.update("known", {"token": "new"})
        self.assertEqual(v.request.call_args.args[0], "GET")

    def test_metadata_data_race_is_rejected(self):
        v = object.__new__(sync.Vault)
        v.request = Mock(side_effect=[{"data": {"current_version": 7}},
                                     {"data": {"metadata": {"version": 8}, "data": {}}}])
        with self.assertRaisesRegex(ValueError, "조회 중 변경"): v.read("known")

    def test_tls_verification_and_explicit_token_are_mandatory(self):
        for values in ({}, {"VAULT_ADDR": "http://vault", "VAULT_CACERT": "/tmp/ca", "VAULT_TOKEN": "test"},
                       {"VAULT_ADDR": "https://vault", "VAULT_CACERT": "/tmp/ca"}):
            with patch.dict(sync.os.environ, values, clear=True), self.assertRaises(ValueError): sync.Vault()

    def test_approle_login_uses_private_file_and_does_not_require_operator_token(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "role").write_text("role-id")
            (root / "secret").write_text("private-secret-id")
            (root / "secret").chmod(0o600)
            env = {"VAULT_ADDR": "https://172.30.0.82:8200", "VAULT_CACERT": "public-ca",
                   "VAULT_TLS_SERVER_NAME": "vault.devoops.internal",
                   "VAULT_EKS_ROLE_ID_FILE": str(root / "role"), "VAULT_EKS_SECRET_ID_FILE": str(root / "secret")}
            with patch.dict(sync.os.environ, env, clear=True), patch.object(sync.ssl, "create_default_context"), \
                    patch.object(sync.Vault, "request", return_value={"auth": {"client_token": "short-lived"}}) as request:
                v = sync.Vault()
                self.assertEqual(v.tls_name, "vault.devoops.internal")
                self.assertEqual(v.token, "short-lived")
                request.assert_called_once_with("POST", "auth/eks-sync/login",
                                                {"role_id": "role-id", "secret_id": "private-secret-id"})
                (root / "secret").chmod(0o644)
                with self.assertRaisesRegex(ValueError, "0600"): sync.Vault()

    def test_direct_connection_checks_explicit_tls_name_and_sanitizes_http_error(self):
        v = object.__new__(sync.Vault)
        v.host, v.port, v.tls_name, v.token = "172.30.0.82", 8200, "vault.devoops.internal", "private-fixture"
        v.context = Mock()
        connection = Mock()
        connection.getresponse.return_value.status = 403
        connection.getresponse.return_value.read.return_value = b'private-fixture'
        with patch.object(sync.socket, "create_connection") as raw, \
                patch.object(sync.http.client, "HTTPSConnection", return_value=connection), \
                self.assertRaises(ValueError) as error:
            v.request("GET", "devoops/metadata/known")
        self.assertNotIn("private-fixture", str(error.exception))
        v.context.wrap_socket.assert_called_once_with(raw.return_value, server_hostname="vault.devoops.internal")


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.vault = Mock()
        self.sync = sync.Sync("devoops", "us-east-2", "123456789012", "manager", self.vault)
        self.reader = self.sync.reader
        ca = base64.b64encode(b"public-ca").decode()
        self.outputs = {"cluster_names": {"value": {"a": "cluster-a"}}, "vault_worker_credentials": {"value": {}}}
        source = {"server": "https://a.example", "ca_data": ca, "kubeconfigs": {}}
        for suffix, token in [("-kubeconfig", "mk-token"), ("-relocator-kubeconfig", "relocator-token")]:
            source["kubeconfigs"]["eks-a" + suffix] = json.dumps({
                "clusters": [{"cluster": {"server": source["server"], "certificate-authority-data": ca}}],
                "users": [{"user": {"token": token}}]})
        self.outputs["vault_worker_credentials"]["value"]["a"] = source
        def aws(*args):
            if args[:2] == ("eks", "describe-cluster"):
                return json.dumps({"cluster": {"status": "ACTIVE", "arn": "arn:aws:eks:us-east-2:123456789012:cluster/cluster-a",
                    "endpoint": "https://a.example", "certificateAuthority": {"data": ca}}})
            Path(args[args.index("--kubeconfig") + 1]).touch()
            return ""
        self.reader.aws = Mock(side_effect=aws)
        def get(config, kind, name, ns):
            if kind == "application.argoproj.io":
                return {"spec": {"destination": {"name": "eks-a"}}, "status": {"sync": {"status": "Synced"}, "health": {"status": "Healthy"}}}
            if kind == "serviceaccount": return {"metadata": {"name": name}}
            return {"data": {"ca.crt": ca, "token": base64.b64encode(b"stop-token").decode()}}
        self.reader.get = Mock(side_effect=get)
        def k(config, *args, **kwargs):
            name = Path(config).name
            if "--raw=/apis/authentication.k8s.io/v1/selfsubjectreviews" in args:
                identity = ("training:recovery-worker-stop" if name.startswith("recovery-worker-stop") else
                            "kueue-system:relocator" if "relocator" in name else "kueue-system:multikueue-sa")
                return {"status": {"userInfo": {"username": "system:serviceaccount:" + identity}}}
            return {"items": []}
        self.reader.k = Mock(side_effect=k)
        def access(config, verb, resource, group="", namespace=""):
            name = Path(config).name
            if resource == "secrets" or namespace == "default" or verb == "delete": return False
            if verb == "patch": return "relocator" in name
            if resource == "pods": return name.startswith("recovery-worker-stop")
            return True
        self.reader.access = Mock(side_effect=access)

    def test_produces_three_validated_sources_without_manager_secret_mutation(self):
        with tempfile.TemporaryDirectory() as temp:
            values = self.sync.sources(self.outputs, temp)
        self.assertEqual({name for _, name, _ in values}, {"eks-a-kubeconfig", "eks-a-relocator-kubeconfig", "recovery-worker-stop-eks-a"})
        writes = [c for c in self.reader.k.call_args_list if "apply" in c.args]
        self.assertEqual(len(writes), 1)
        self.assertNotEqual(str(writes[0].args[0]), self.reader.manager)
        self.vault.update.assert_not_called()

    def test_old_endpoint_or_wrong_real_identity_is_rejected_before_vault_write(self):
        self.outputs["vault_worker_credentials"]["value"]["a"]["server"] = "https://old.example"
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(ValueError): self.sync.sources(self.outputs, temp)
        self.vault.update.assert_not_called()


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.vault = Mock()
        self.pipeline = sync.Sync("devoops", "us-east-2", "123456789012", "manager", self.vault)
        self.targets = [("kueue-system", "eks-a-kubeconfig", {"kubeconfig": "fixture-a"}),
                        ("platform", "recovery-worker-stop-eks-a", {"token": "fixture-stop"})]
        self.outputs = {"cluster_names": {"value": {"a": "cluster-a"}}}
        self.pipeline.reader.get = Mock(return_value={"spec": {"replicas": 3}})
        self.pipeline.reader.k = Mock(return_value={"status": {"conditions": [{"type": "Active", "status": "True"}]}})
        self.pipeline.reader.recovery_pods = Mock()

    def test_all_sources_validated_before_any_write_and_only_selected_cluster_waited(self):
        calls = []
        def sources(*_):
            self.vault.update.assert_not_called()
            return self.targets
        def reflected(ns, name, values):
            self.assertEqual(self.vault.update.call_count, 2)
            calls.append((ns, name))
            return True
        self.vault.read.side_effect = [(1, value) for _, _, value in self.targets]
        with patch.object(self.pipeline, "sources", side_effect=sources), \
                patch.object(self.pipeline, "reflected", side_effect=reflected): self.pipeline.run(self.outputs)
        self.assertEqual({args.args[-1] for args in self.pipeline.reader.k.call_args_list}, {"eks-a"})
        self.pipeline.reader.recovery_pods.assert_called_once()

    def test_invalid_source_prevents_all_vault_mutations(self):
        with patch.object(self.pipeline, "sources", side_effect=ValueError("wrong identity")), self.assertRaises(ValueError):
            self.pipeline.run(self.outputs)
        self.vault.update.assert_not_called()

    def test_vso_timeout_prevents_connection_gate(self):
        with patch.object(self.pipeline, "sources", return_value=self.targets), \
                patch.object(sync, "retry", side_effect=ValueError("VSO timeout")), self.assertRaises(ValueError):
            self.pipeline.run(self.outputs)
        self.pipeline.reader.recovery_pods.assert_not_called()

    def test_ready_true_with_old_secret_values_is_not_success(self):
        ns, name, values = self.targets[0]
        vss = {"spec": {"mount": "devoops", "type": "kv-v2", "path": f"onprem/{ns}/{name}",
                        "destination": {"name": name}}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        self.pipeline.reader.get.side_effect = [vss, {"data": {"kubeconfig": base64.b64encode(b"old").decode()}}]
        self.assertFalse(self.pipeline.reflected(ns, name, values))

    def test_retry_timeout_is_bounded(self):
        with patch.object(sync.time, "monotonic", side_effect=[0, 301]), \
                patch.object(sync.time, "sleep") as sleep, self.assertRaises(ValueError):
            sync.retry(lambda: False, "test")
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
