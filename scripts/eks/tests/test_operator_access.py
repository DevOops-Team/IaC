import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("operator_access", Path(__file__).parents[1] / "install_operator_access.py")
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)
ACCOUNT = "123456789012"
USER = f"arn:aws:sts::{ACCOUNT}:assumed-role/AWSReservedSSO_DevOopsGpuFaultOperator_abcdef/solky"


class OperatorAccessTests(unittest.TestCase):
    def test_only_gpu_solky_session_can_receive_write(self):
        for username in [USER.replace("/solky", "/rose"), USER.replace("GpuFault", "Monitoring"),
                         USER.replace(ACCOUNT, "000000000000")]:
            with self.assertRaises(ValueError):
                mod.manifests(ACCOUNT, username)

    def test_preserves_fixed_pod_names_and_security_policy(self):
        objects = mod.manifests(ACCOUNT, USER)
        self.assertEqual(len(objects), 7)
        binding = objects[-1]
        self.assertEqual(binding["kind"], "RoleBinding")
        self.assertEqual(binding["subjects"], [{"kind": "User", "name": USER, "apiGroup": "rbac.authorization.k8s.io"}])
        role = next(o for o in objects if o["kind"] == "Role")
        self.assertEqual(role["metadata"]["namespace"], "monitoring")
        self.assertEqual(set(role["rules"][1]["resourceNames"]), {"net-block", "gpu-clock", "xid-test"})
        policy = next(o for o in objects if o["kind"] == "ValidatingAdmissionPolicy")
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        self.assertIn(USER, policy["spec"]["matchConditions"][0]["expression"])
        self.assertEqual(len(policy["spec"]["validations"]), 13)
        self.assertNotIn("__ACCOUNT_ID__", json.dumps(objects))
        self.assertNotIn("__FAULT_USERNAME__", json.dumps(objects))

    def test_all_dry_runs_precede_mutation_and_write_binding_is_last(self):
        calls = []
        def run(args, **kwargs):
            if "apply" in args:
                calls.append(("--dry-run=server" in args, json.loads(kwargs["data"])["kind"]))
                return ""
            return json.dumps({"metadata": {"generation": 1}, "status": {"observedGeneration": 1}})
        with patch.object(mod, "command", side_effect=run):
            mod.install(mod.manifests(ACCOUNT, USER), ["kubectl"], sleep=lambda _: None)
        self.assertTrue(all(dry for dry, _ in calls[:7]))
        self.assertTrue(all(not dry for dry, _ in calls[7:]))
        self.assertEqual(calls[-1], (False, "RoleBinding"))

    def test_admission_failure_never_grants_write_binding(self):
        applied = []
        def run(args, **kwargs):
            if "apply" in args:
                obj = json.loads(kwargs["data"])
                if "--dry-run=server" not in args:
                    applied.append(obj["kind"])
                    if obj["kind"] == "ValidatingAdmissionPolicyBinding":
                        raise RuntimeError("admission binding rejected")
                return ""
            return json.dumps({"metadata": {"generation": 1}, "status": {"observedGeneration": 1}})
        with patch.object(mod, "command", side_effect=run), self.assertRaises(RuntimeError):
            mod.install(mod.manifests(ACCOUNT, USER), ["kubectl"], sleep=lambda _: None)
        self.assertNotIn("RoleBinding", applied)

    def test_unreviewed_cel_warning_never_grants_write_binding(self):
        def run(args, **kwargs):
            if "apply" in args:
                return ""
            return json.dumps({"metadata": {"generation": 1}, "status": {"observedGeneration": 1,
                              "typeChecking": {"expressionWarnings": [{"fieldRef": "spec.validations[0].expression", "warning": "unknown field"}]}}})
        with patch.object(mod, "command", side_effect=run), self.assertRaisesRegex(RuntimeError, "CEL"):
            mod.install(mod.manifests(ACCOUNT, USER), ["kubectl"], sleep=lambda _: None)


if __name__ == "__main__":
    unittest.main()
