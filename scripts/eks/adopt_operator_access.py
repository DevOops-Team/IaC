"""기존 수동 Access Entry를 중복 생성하지 않고 현재 eks state로 인수한다."""
import json
import os
import re
import subprocess

ROLE_NAMES = {"DevOopsMonitoringOperator", "DevOopsGpuFaultOperator"}


def adopt(tf, aws):
    outputs = json.loads(tf(["output", "-json"], capture=True))
    names = outputs.get("cluster_names", {}).get("value", {})
    if not names:
        return
    state = set(tf(["state", "list"], capture=True).splitlines())
    roles = aws(["iam", "list-roles", "--path-prefix", "/aws-reserved/sso.amazonaws.com/"])["Roles"]
    for alias, cluster in names.items():
        if alias not in "abc" or len(alias) != 1 or cluster != f"devoops-prod-eks-{alias}":
            raise ValueError("운영자 접근 인수 대상 클러스터가 예상과 다릅니다")
        entries = aws(["eks", "list-access-entries", "--cluster-name", cluster], missing_ok=True)
        if entries is None:
            continue
        for name in sorted(ROLE_NAMES):
            address = f'module.eks["{alias}"].aws_eks_access_entry.operator["{name}"]'
            if address in state:
                continue
            matches = [r["Arn"] for r in roles if re.fullmatch("AWSReservedSSO_" + name + "_[0-9a-f]+", r["RoleName"])]
            if len(matches) != 1:
                raise ValueError(f"{name} 역할은 정확히 하나 있어야 합니다")
            arn = matches[0]
            if arn not in entries["accessEntries"]:
                continue
            entry = aws(["eks", "describe-access-entry", "--cluster-name", cluster, "--principal-arn", arn])["accessEntry"]
            if entry["type"] != "STANDARD" or entry.get("kubernetesGroups") != ["devoops:observability-readers"]:
                raise ValueError("기존 운영자 entry 범위가 예상과 다릅니다. 임의 덮어쓰기를 중단합니다")
            tf(["import", "-input=false", address, cluster + ":" + arn])
            print(f"-- {cluster}/{name} 기존 Access Entry state 인수 완료", flush=True)


def run(runner):
    env = {k: v for k, v in os.environ.items() if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}}
    def aws(args, missing_ok=False):
        result = subprocess.run(["aws", *args, "--profile", runner.profile, "--region", runner.region,
                                 "--output", "json", "--no-cli-pager"], capture_output=True,
                                encoding="utf-8", timeout=60, env=env)
        if result.returncode:
            if missing_ok and "ResourceNotFoundException" in result.stderr:
                return None
            raise ValueError("기존 운영자 entry 조회 실패: AWS 인증·권한을 확인하세요")
        return json.loads(result.stdout)
    def tf(args, capture=False):
        if args[0] == "import":
            args = [*args[:2], *runner.args, *args[2:]]
        return runner.tf(args, capture=capture)
    adopt(tf, aws)
