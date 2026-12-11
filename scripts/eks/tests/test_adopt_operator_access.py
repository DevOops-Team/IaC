import importlib.util
import json
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location("adopt_operator_access", Path(__file__).parents[1] / "adopt_operator_access.py")
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


class AdoptionTests(unittest.TestCase):
    def test_empty_state_never_queries_or_imports(self):
        def tf(args, capture=False):
            self.assertEqual(args, ["output", "-json"])
            return "{}"
        def aws(*args, **kwargs):
            self.fail("새 클러스터 생성에는 인수 조회가 필요하지 않다")
        mod.adopt(tf, aws)

    def test_manual_entries_import_once_and_already_managed_entries_are_skipped(self):
        imports = []
        names = sorted(mod.ROLE_NAMES)
        roles = [{"RoleName": f"AWSReservedSSO_{n}_abcdef", "Arn": f"arn:aws:iam::123456789012:role/AWSReservedSSO_{n}_abcdef"} for n in names]
        def tf(args, capture=False):
            if args[0] == "output":
                return json.dumps({"cluster_names": {"value": {"a": "devoops-prod-eks-a"}}})
            if args[0] == "state":
                return f'module.eks["a"].aws_eks_access_entry.operator["{names[0]}"]'
            imports.append(args)
        def aws(args, **kwargs):
            if args[0] == "iam": return {"Roles": roles}
            if args[1] == "list-access-entries": return {"accessEntries": [r["Arn"] for r in roles]}
            return {"accessEntry": {"type": "STANDARD", "kubernetesGroups": ["devoops:observability-readers"]}}
        mod.adopt(tf, aws)
        self.assertEqual(len(imports), 1)
        self.assertIn(names[1], imports[0][2])

    def test_existing_different_group_is_not_overwritten(self):
        role = {"RoleName": "AWSReservedSSO_DevOopsGpuFaultOperator_abcdef", "Arn": "arn:aws:iam::123456789012:role/gpu"}
        def tf(args, capture=False):
            if args[0] == "output": return json.dumps({"cluster_names": {"value": {"a": "devoops-prod-eks-a"}}})
            if args[0] == "state": return ""
            self.fail("다른 권한의 entry는 import하지 않는다")
        def aws(args, **kwargs):
            if args[0] == "iam": return {"Roles": [role]}
            if args[1] == "list-access-entries": return {"accessEntries": [role["Arn"]]}
            return {"accessEntry": {"type": "STANDARD", "kubernetesGroups": ["admins"]}}
        with self.assertRaisesRegex(ValueError, "범위"):
            mod.adopt(tf, aws)
