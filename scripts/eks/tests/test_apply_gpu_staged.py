"""신규 생성·부분 재실행·실패 경계 검증. AWS 호출과 Terraform 적용은 모의 실행한다."""
import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import subprocess

SPEC = importlib.util.spec_from_file_location("staged", Path(__file__).resolve().parents[1] / "apply_gpu_staged.py")
staged = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(staged)


def group(alias="a", role="training", actions=None, before=None, zero=False):
    target = 4 if role == "training" else 1
    values = {"cluster_name": f"devoops-prod-eks-{alias}",
              "node_group_name": f"devoops-prod-eks-{alias}-gpu-{role}",
              "scaling_config": [{"min_size": 0 if zero else target, "desired_size": 0 if zero else target, "max_size": target}],
              "subnet_ids": [f"subnet-{alias}"], "instance_types": ["g4dn.xlarge"], "capacity_type": "SPOT"}
    return {"address": f'module.eks["{alias}"].aws_eks_node_group.gpu["{role}"]',
            "change": {"actions": actions or ["create"], "before": before, "after": values}}


def plan(*groups):
    return {"resource_changes": list(groups)}


class FakeRunner:
    def __init__(self, plans, fail_active=False, fail_apply=False):
        self.plans, self.fail_active, self.fail_apply = iter(plans), fail_active, fail_apply
        self.calls = []

    def plan(self, path, groups=()):
        self.calls.append(("plan", set(groups)))
        return next(self.plans)

    def apply(self, path, label):
        self.calls.append(("apply", label))
        if self.fail_apply:
            raise ValueError("모의 apply 실패")

    def sync_credentials(self):
        self.calls.append(("sync",))

    def ready(self, baseline):
        self.calls.append(("ready", set(baseline)))

    def active(self, item):
        self.calls.append(("active", item["address"]))
        if self.fail_active:
            raise ValueError("not active")


class StagedApplyTests(unittest.TestCase):
    def execute(self, runner, phase="prepare"):
        with tempfile.TemporaryDirectory() as tmp:
            staged.execute(runner, tmp, phase)

    def test_prepare_creates_six_empty_groups_and_never_scales(self):
        new = [group(a, r) for a in "abc" for r in ("training", "spare")]
        empty = [group(a, r, zero=True) for a in "abc" for r in ("training", "spare")]
        runner = FakeRunner([plan(*new), plan(*empty)])
        self.execute(runner)
        self.assertEqual([c[0] for c in runner.calls], ["plan", "plan", "apply"] + ["active"] * 6 + ["sync"])

    def test_prepare_resume_holds_empty_group_without_touching_running_group(self):
        old = group(actions=["no-op"])
        old["change"]["before"] = copy.deepcopy(old["change"]["after"])
        zero = group("b", zero=True)["change"]["after"]
        target = group("b", actions=["update"], before=zero)
        held = group("b", actions=["no-op"], before=zero, zero=True)
        runner = FakeRunner([plan(old, target), plan(old, held)])
        self.execute(runner)
        self.assertEqual(runner.calls[1], ("plan", {"b/training"}))
        self.assertEqual(len([c for c in runner.calls if c[0] == "apply"]), 1)

    def test_start_requires_existing_groups_and_preflight_before_fresh_plan_apply(self):
        target = group(actions=["update"], before=group(zero=True)["change"]["after"])
        runner = FakeRunner([plan(target), plan(target)])
        self.execute(runner, "start")
        self.assertEqual([c[0] for c in runner.calls], ["plan", "sync", "ready", "plan", "apply"])
        runner = FakeRunner([plan(group())])
        with self.assertRaises(ValueError):self.execute(runner, "start")
        self.assertFalse(any(c[0] == "apply" for c in runner.calls))

    def test_readiness_failure_never_scales(self):
        target = group(actions=["update"], before=group(zero=True)["change"]["after"])
        runner = FakeRunner([plan(target)])
        def fail(_):raise ValueError("old credentials")
        runner.ready = fail
        with self.assertRaises(ValueError):self.execute(runner, "start")
        self.assertFalse(any(c[0] == "apply" for c in runner.calls))

    def test_failed_vault_sync_blocks_readiness_and_gpu_start(self):
        target = group(actions=["update"], before=group(zero=True)["change"]["after"])
        runner = FakeRunner([plan(target)])
        def fail(): raise ValueError("CAS conflict")
        runner.sync_credentials = fail
        with self.assertRaises(ValueError): self.execute(runner, "start")
        self.assertFalse(any(c[0] in ("ready", "apply") for c in runner.calls))

    def test_replacement_shrink_and_purchase_switch_are_refused(self):
        for bad in (group(actions=["delete", "create"]),
                    group(actions=["update"], before=group()["change"]["after"], zero=True)):
            runner = FakeRunner([plan(bad)])
            with self.assertRaises(ValueError):self.execute(runner)
            self.assertFalse(any(c[0] == "apply" for c in runner.calls))

    def test_bootstrap_must_not_zero_running_group(self):
        old = group(actions=["no-op"])
        before = copy.deepcopy(old["change"]["after"]);old["change"]["before"] = before
        runner = FakeRunner([plan(old, group("b")), plan(group(actions=["update"], before=before, zero=True), group("b", zero=True))])
        with self.assertRaises(ValueError):self.execute(runner)
        self.assertFalse(any(c[0] == "apply" for c in runner.calls))

    def test_failed_prepare_never_scales(self):
        for fail in ("fail_apply", "fail_active"):
            runner = FakeRunner([plan(group()), plan(group(zero=True))], **{fail: True})
            with self.assertRaises(ValueError):self.execute(runner)
            self.assertEqual(len([c for c in runner.calls if c[0] == "apply"]), 1)

    def test_start_replans_and_refuses_changed_target_or_group_set(self):
        target = group(actions=["update"], before=group(zero=True)["change"]["after"])
        for final in (plan(), plan(group("b")), plan(group(actions=["update"], zero=True))):
            runner = FakeRunner([plan(target), final])
            with self.assertRaises(ValueError):self.execute(runner, "start")
            self.assertFalse(any(c[0] == "apply" for c in runner.calls))

    def test_plan_only_never_applies_checks_or_scales(self):
        runner = FakeRunner([plan(group()), plan(group(zero=True))])
        with tempfile.TemporaryDirectory() as tmp:
            staged.execute(runner, tmp, "prepare", True)
        self.assertFalse(any(c[0] in ("apply", "active", "ready", "sync") for c in runner.calls))
        target = group(actions=["update"], before=group(zero=True)["change"]["after"])
        runner = FakeRunner([plan(target)])
        with tempfile.TemporaryDirectory() as tmp:
            staged.execute(runner, tmp, "start", True)
        self.assertEqual([c[0] for c in runner.calls], ["plan"])

    def test_start_refuses_pending_base_change_before_readiness(self):
        target = group(actions=["update"], before=group(zero=True)["change"]["after"])
        cpu = {"address": 'module.eks["a"].aws_launch_template.cpu', "change": {"actions": ["update"], "before": {}, "after": {}}}
        runner = FakeRunner([plan(target, cpu)])
        with self.assertRaises(ValueError):self.execute(runner, "start")
        self.assertFalse(any(c[0] in ("ready", "apply") for c in runner.calls))

    def test_prepare_does_not_increase_existing_positive_target(self):
        before = group()["change"]["after"]
        before["scaling_config"] = [{"min_size": 2, "desired_size": 2, "max_size": 4}]
        runner = FakeRunner([plan(group(actions=["update"], before=before))])
        with self.assertRaises(ValueError):self.execute(runner)
        self.assertFalse(any(c[0] == "apply" for c in runner.calls))

    def test_unsupported_options_cannot_bypass_plan_checks(self):
        for args in (["-target=x"], ["-replace=x"], ["existing.tfplan"], ["-destroy"], ["-refresh=false"],
                     ["-var=gpu_bootstrap_groups=[]"], ["-lock=false"], ["-out=x"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                staged.validate_args(args)
        staged.validate_args(["-var-file=terraform.local.tfvars", "-var", "deployment_profile=spot", "-parallelism=6"])

    def test_active_check_rejects_wrong_account_or_state_and_strips_proxy(self):
        runner = staged.Runner(".", "devoops", "us-east-2", "123456789012", True, [])
        prefix = "arn:aws:eks:us-east-2:123456789012:nodegroup/devoops-prod-eks-a/devoops-prod-eks-a-gpu-training/id"
        for status, arn, valid in (("ACTIVE", prefix, True), ("CREATE_FAILED", prefix, False),
                                   ("ACTIVE", prefix.replace("123456789012", "999999999999"), False)):
            with patch.object(staged.subprocess, "run", return_value=subprocess.CompletedProcess([], 0,
                 staged.json.dumps({"nodegroup": {"status": status, "nodegroupArn": arn}}))) as call:
                if valid:
                    runner.active(group())
                else:
                    with self.assertRaises(ValueError):
                        runner.active(group())
                self.assertFalse(any(k.lower().endswith("_proxy") and k.lower() != "no_proxy" for k in call.call_args.kwargs["env"]))


if __name__ == "__main__":
    unittest.main()
