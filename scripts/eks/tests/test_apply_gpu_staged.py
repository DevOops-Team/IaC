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

    def active(self, item):
        self.calls.append(("active", item["address"]))
        if self.fail_active:
            raise ValueError("not active")


class StagedApplyTests(unittest.TestCase):
    def execute(self, runner):
        with tempfile.TemporaryDirectory() as tmp:
            staged.execute(runner, tmp)

    def test_six_new_groups_create_zero_verify_active_then_scale(self):
        new = [group(a, r) for a in "abc" for r in ("training", "spare")]
        empty = [group(a, r, zero=True) for a in "abc" for r in ("training", "spare")]
        scaled = [group(a, r, ["update"], before=z["change"]["after"]) for (a, r), z in zip(
            [(a, r) for a in "abc" for r in ("training", "spare")], empty)]
        runner = FakeRunner([plan(*new), plan(*empty), plan(*scaled)])
        self.execute(runner)
        self.assertEqual(len([c for c in runner.calls if c[0] == "active"]), 6)
        self.assertEqual([c[0] for c in runner.calls], ["plan", "plan", "apply"] + ["active"] * 6 + ["plan", "apply"])

    def test_existing_five_and_one_new_only_new_group_is_zero(self):
        old = group(actions=["no-op"])
        old["change"]["before"] = copy.deepcopy(old["change"]["after"])
        new = group("b", "spare")
        empty = group("b", "spare", zero=True)
        final = group("b", "spare", ["update"], before=empty["change"]["after"])
        runner = FakeRunner([plan(old, new), plan(old, empty), plan(old, final)])
        self.execute(runner)
        self.assertEqual(runner.calls[1], ("plan", {"b/spare"}))

    def test_resume_after_bootstrap_never_repeats_zero_phase(self):
        empty = group(zero=True)["change"]["after"]
        runner = FakeRunner([plan(group(actions=["update"], before=empty))])
        self.execute(runner)
        self.assertEqual([c[0] for c in runner.calls], ["plan", "apply"])

    def test_failed_group_replacement_or_existing_shrink_is_refused_before_apply(self):
        for bad in (group(actions=["delete", "create"]),
                    group(actions=["update"], before=group()["change"]["after"], zero=True)):
            runner = FakeRunner([plan(bad)])
            with self.assertRaises(ValueError):
                self.execute(runner)
            self.assertFalse(any(c[0] == "apply" for c in runner.calls))

    def test_bootstrap_must_not_zero_existing_group(self):
        old = group(actions=["no-op"])
        before = copy.deepcopy(old["change"]["after"])
        old["change"]["before"] = before
        runner = FakeRunner([plan(old, group("b")),
                             plan(group(actions=["update"], before=before, zero=True), group("b", zero=True))])
        with self.assertRaises(ValueError):
            self.execute(runner)
        self.assertFalse(any(c[0] == "apply" for c in runner.calls))

    def test_partial_failure_never_starts_scale(self):
        for fail in ("fail_apply", "fail_active"):
            runner = FakeRunner([plan(group()), plan(group(zero=True))], **{fail: True})
            with self.assertRaises(ValueError):
                self.execute(runner)
            self.assertEqual(len([c for c in runner.calls if c[0] == "plan"]), 2)
            self.assertEqual(len([c for c in runner.calls if c[0] == "apply"]), 1)

    def test_changed_target_or_new_group_during_scale_is_refused(self):
        for final in (plan(group("b")), plan(group(actions=["update"], zero=True))):
            runner = FakeRunner([plan(group()), plan(group(zero=True)), final])
            with self.assertRaises(ValueError):
                self.execute(runner)
            self.assertEqual(len([c for c in runner.calls if c[0] == "apply"]), 1)

    def test_unsupported_options_cannot_bypass_plan_checks(self):
        for args in (["-target=x"], ["-replace=x"], ["existing.tfplan"], ["-destroy"], ["-refresh=false"],
                     ["-var=gpu_bootstrap_groups=[]"], ["-lock=false"], ["-out=x"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                staged.validate_args(args)
        staged.validate_args(["-var-file=terraform.local.tfvars", "-var", "deployment_profile=full", "-parallelism=6"])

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
