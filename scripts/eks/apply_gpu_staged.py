"""GPU-338: 기반 prepare와 준비 검사 후 GPU start를 분리한다.

AWS 변경은 Terraform 저장 plan으로만 실행한다. 기존 그룹의 축소·교체는 거부한다.
plan/state JSON은 메모리에서만 읽고 저장 plan은 권한을 제한한 임시 디렉터리에 둔다.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


GPU = re.compile(r'^module\.eks\["([abc])"\]\.aws_eks_node_group\.gpu\["(training|spare)"\]$')
BOOTSTRAP = "gpu_bootstrap_groups"


def validate_args(args):
    """저장 plan·target·replace·삭제 옵션으로 단계별 안전 검사를 우회하지 않는다."""
    paired = {"-var", "-var-file", "-parallelism", "-lock-timeout"}
    singles = {"-no-color", "-compact-warnings"}
    i = 0
    while i < len(args):
        arg = args[i]
        key = arg.split("=", 1)[0]
        if key in paired:
            if "=" not in arg:
                i += 1
                if i == len(args):
                    raise ValueError(f"{key} 값이 필요합니다")
            if BOOTSTRAP in arg or BOOTSTRAP in args[i]:
                raise ValueError("gpu_bootstrap_groups는 실행기가 관리합니다")
        elif arg not in singles:
            raise ValueError("EKS 단계별 apply에는 변수 파일·변수·병렬 수·lock-timeout만 지정할 수 있습니다")
        i += 1


def gpu_changes(plan):
    result = {}
    for item in plan.get("resource_changes", []):
        address = item["address"]
        change = item["change"]
        # 교체는 확보된 노드를 잃을 수 있으므로 전용 수동 복구로 분리한다.
        if item.get("mode", "managed") == "managed" and "delete" in change["actions"]:
            raise ValueError(f"삭제·교체 plan은 자동 실행하지 않습니다: {address}")
        match = GPU.fullmatch(address)
        if not match:
            continue
        after = change.get("after") or {}
        scaling = after.get("scaling_config", [{}])[0]
        before = change.get("before") or {}
        old = before.get("scaling_config", [{}])[0]
        if old and any(scaling.get(k, -1) < old.get(k, 0) for k in ("min_size", "desired_size", "max_size")):
            raise ValueError(f"기존 GPU 그룹 축소를 거부합니다: {address}")
        result["/".join(match.groups())] = item
    return result


def new_groups(plan):
    return {key for key, item in gpu_changes(plan).items() if item["change"]["actions"] == ["create"]}


def verify_bootstrap(plan, selected, baseline):
    current = gpu_changes(plan)
    if new_groups(plan) != {key for key, item in baseline.items() if item["change"]["actions"] == ["create"]}:
        raise ValueError("신규 그룹 집합이 바뀌었습니다. 최신 상태로 재실행하세요")
    for key, item in current.items():
        after = item["change"]["after"]
        expected = baseline[key]["change"]["after"]
        scaling = after["scaling_config"][0]
        target = expected["scaling_config"][0]
        if key in selected:
            if scaling != {**target, "min_size": 0, "desired_size": 0}:
                raise ValueError(f"신규 그룹이 0대 생성 조건과 다릅니다: {key}")
        elif scaling != target:
            raise ValueError(f"기존 그룹 목표가 바뀌었습니다: {key}")
        for field in ("subnet_ids", "instance_types", "capacity_type", "node_group_name"):
            if after.get(field) != expected.get(field):
                raise ValueError(f"단계 사이 GPU 구성 변경: {key}/{field}")


def verify_scale(plan, baseline):
    if new_groups(plan):
        raise ValueError("증설 단계에서 신규 GPU 생성이 발견됐습니다. 최신 상태로 재실행하세요")
    current = gpu_changes(plan)
    if set(current) != set(baseline):
        raise ValueError("증설 단계 GPU 그룹 집합이 바뀌었습니다")
    for key, item in current.items():
        if key not in baseline or item["change"]["after"]["scaling_config"] != baseline[key]["change"]["after"]["scaling_config"]:
            raise ValueError(f"원래 GPU 목표와 증설 plan이 다릅니다: {key}")


def verify_start_plan(plan):
    """GPU 시작 단계는 증설만 허용한다. 기반 변경은 prepare에서 먼저 끝낸다."""
    for item in plan.get("resource_changes", []):
        c = item["change"]
        if item.get("mode", "managed") != "managed" or c["actions"] == ["no-op"]:
            continue
        if not GPU.fullmatch(item["address"]) or c["actions"] != ["update"]:
            raise ValueError("기반 변경이 남았습니다. prepare 후 다시 start하세요: " + item["address"])
        before, after = c.get("before") or {}, c.get("after") or {}
        unknown = c.get("after_unknown") or {}
        changed = {key for key in set(before) | set(after)
                   if before.get(key) != after.get(key) and not unknown.get(key)}
        if changed - {"scaling_config"}:
            raise ValueError("GPU 증설 외 설정 변경을 거부합니다: " + item["address"])


class Runner:
    def __init__(self, root, profile, region, account, yes, args):
        self.root = Path(root).resolve()
        self.profile, self.region, self.account = profile, region, account
        self.yes, self.args = yes, args

    def tf(self, args, capture=False):
        return subprocess.run(
            ["terraform", f"-chdir={self.root}", *args], check=True,
            stdout=subprocess.PIPE if capture else None, encoding="utf-8",
        ).stdout

    def plan(self, path, groups=()):
        # 마지막 -var가 tfvars·환경 변수보다 우선. 정상 단계에는 빈 집합을 강제한다.
        self.tf(["plan", "-input=false", *self.args,
                 "-var=" + BOOTSTRAP + "=" + json.dumps(sorted(groups)), "-out=" + str(path)])
        return json.loads(self.tf(["show", "-json", str(path)], capture=True))

    def apply(self, path, label):
        if not self.yes and input(f"{label} 저장 plan을 적용하려면 yes 입력: ") != "yes":
            raise ValueError("사용자가 적용을 취소했습니다")
        self.tf(["apply", "-input=false", str(path)])

    def sync_credentials(self):
        from sync_vault_credentials import Sync
        outputs = json.loads(self.tf(["output", "-json"], capture=True))
        Sync(self.profile, self.region, self.account, self.manager).run(outputs)

    def ready(self, baseline):
        from prepare_gpu_start import Readiness
        outputs = json.loads(self.tf(["output", "-json"], capture=True))
        aliases = sorted({key.split("/")[0] for key in baseline})
        if not aliases:
            raise ValueError("증설할 GPU 그룹이 없습니다")
        Readiness(self.profile, self.region, self.account, self.manager).check(outputs, aliases)

    def active(self, item):
        after = item["change"]["after"]
        cluster, group = after.get("cluster_name"), after.get("node_group_name")
        if not cluster or not group:
            raise ValueError("생성 대상 클러스터·노드그룹 이름이 확정되지 않았습니다")
        env = os.environ.copy()
        # Kubernetes용 SOCKS는 AWS CLI가 사용할 수 없다.
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env.pop(key, None)
        result = subprocess.run(
            ["aws", "eks", "describe-nodegroup", "--cluster-name", cluster, "--nodegroup-name", group,
             "--profile", self.profile, "--region", self.region, "--output", "json", "--no-cli-pager"],
            env=env, capture_output=True, encoding="utf-8", timeout=60,
        )
        if result.returncode:
            raise ValueError(f"ACTIVE 확인 실패: {group}. AWS 인증·접속 상태를 확인하세요")
        ng = json.loads(result.stdout)["nodegroup"]
        expected = f"arn:aws:eks:{self.region}:{self.account}:nodegroup/{cluster}/{group}/"
        if ng.get("status") != "ACTIVE" or not ng.get("nodegroupArn", "").startswith(expected):
            raise ValueError(f"계정·리전·ACTIVE 조건 확인 실패: {group}")


def execute(runner, temp, phase="prepare", plan_only=False):
    final_path = Path(temp) / "target.tfplan"
    target = runner.plan(final_path)
    baseline = gpu_changes(target)
    for key, item in baseline.items():
        scaling = item["change"]["after"]["scaling_config"][0]
        if scaling["min_size"] <= 0 or not scaling["min_size"] == scaling["desired_size"] == scaling["max_size"]:
            raise ValueError(f"정상 목표는 양수 고정 수량이어야 합니다: {key}")
    selected = new_groups(target)
    if phase == "start":
        verify_start_plan(target)
        if selected:
            raise ValueError("GPU 그룹 생성이 필요합니다. prepare를 먼저 실행하세요")
        if plan_only:
            print("-- start 목표 plan 확인. 준비 검사·증설은 실행하지 않았습니다", flush=True)
            return
        runner.sync_credentials()
        runner.ready(baseline)
        # 준비 검사 동안 설정·state가 바뀌었을 수 있으므로 새 plan을 다시 검증한다.
        target = runner.plan(final_path)
        verify_scale(target, baseline)
        verify_start_plan(target)
        runner.apply(final_path, "GPU 목표 수량")
        print("-- GPU 목표 적용 완료. Node Ready·GPU 인식·on-check는 별도 확인하세요", flush=True)
        return
    selected |= {key for key, item in baseline.items()
                 if item["change"].get("before") and
                 item["change"]["before"]["scaling_config"][0]["desired_size"] == 0 and
                 item["change"]["before"]["scaling_config"][0]["min_size"] == 0}
    for key, item in baseline.items():
        before = item["change"].get("before")
        if before and key not in selected and before["scaling_config"] != item["change"]["after"]["scaling_config"]:
            raise ValueError("prepare는 실행 중 GPU 수량을 바꾸지 않습니다. 준비 후 start하세요: " + key)
    if selected:
        print("-- GPU 준비(신규·대기 그룹 0대): " + ", ".join(sorted(selected)), flush=True)
        bootstrap_path = Path(temp) / "bootstrap.tfplan"
        bootstrap = runner.plan(bootstrap_path, selected)
        verify_bootstrap(bootstrap, selected, baseline)
        # AWS 조회에 필요한 이름이 알려져 있는지 변경 전에 확인한다.
        staged = gpu_changes(bootstrap)
        if any(not staged[key]["change"]["after"].get(f) for key in selected for f in ("cluster_name", "node_group_name")):
            raise ValueError("신규 GPU 그룹 이름이 미확정입니다")
        if plan_only:
            print("-- prepare plan 확인. 신규·대기 GPU 0대, apply 없음", flush=True)
            return
        runner.apply(bootstrap_path, "GPU 0대 준비")
        for key in sorted(selected):
            runner.active(staged[key])
    else:
        if plan_only:
            return
        runner.apply(final_path, "기존 GPU 수량 유지 · 기반 설정")
    runner.sync_credentials()
    print("-- prepare 완료. 신규·대기 GPU는 0대 유지. 자격증명·GitOps 준비 후 --gpu-phase start로 증설하세요", flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", required=True)
    p.add_argument("--profile", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--account", required=True)
    p.add_argument("--plan-only", action="store_true")
    p.add_argument("--phase", choices=["prepare", "start"], default="prepare")
    p.add_argument("--manager-kubeconfig", required=True)
    p.add_argument("-auto-approve", action="store_true", dest="yes")
    p.add_argument("args", nargs=argparse.REMAINDER)
    a = p.parse_args()
    args = a.args[1:] if a.args[:1] == ["--"] else a.args
    validate_args(args)
    # tempfile 기본 권한 + umask로 저장 plan(시크릿 포함 가능)을 보호한다.
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="devoops-gpu-staged-") as temp:
        runner = Runner(a.root, a.profile, a.region, a.account, a.yes, args)
        runner.manager = a.manager_kubeconfig
        if not a.plan_only:
            # Verify local dependencies and Vault authentication BEFORE changing AWS infrastructure.
            from sync_vault_credentials import Vault
            Vault().request("GET", "auth/token/lookup-self")
            if a.phase == "prepare":
                from adopt_operator_access import run as adopt_operator_access
                adopt_operator_access(runner)
        execute(runner, temp, a.phase, a.plan_only)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        # CalledProcessError에는 변수 인자가 포함될 수 있어 명령 전체를 출력하지 않는다.
        message = str(exc) if isinstance(exc, ValueError) else "외부 명령 실패. 현재 state를 확인하고 재실행하세요"
        raise SystemExit("error: " + message)
