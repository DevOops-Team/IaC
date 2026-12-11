"""EKS 재생성 후 조회 RBAC와 solky 전용 장애 주입 제한을 함께 복원한다."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


def aws_environment():
    return {k: v for k, v in os.environ.items() if k.lower() not in
            {"http_proxy", "https_proxy", "all_proxy"}}


def command(args, *, data=None, env=None):
    result = subprocess.run(args, input=data, capture_output=True, text=True,
                            encoding="utf-8", timeout=90, env=env)
    if result.returncode:
        # 외부 응답/인증 관련 stderr 원문을 로그에 복사하지 않는다.
        raise RuntimeError(f"{args[0]} {args[1]} 실패 (exit={result.returncode}). 대상·인증·권한·프록시를 확인한다.")
    return result.stdout


def manifests(account, username):
    if not re.fullmatch(r"\d{12}", account):
        raise ValueError("계정 ID 형식 오류")
    if not re.fullmatch(r"arn:aws:sts::" + account +
                        r":assumed-role/AWSReservedSSO_DevOopsGpuFaultOperator_[0-9a-f]+/solky", username):
        raise ValueError("장애 주입은 지정 계정 GPU 역할의 solky 세션만 허용한다")
    template = Path(__file__).with_name("operator-access.json").read_text(encoding="utf-8")
    objects = json.loads(template.replace("__ACCOUNT_ID__", account)
                        .replace("__FAULT_USERNAME__", username))
    # 쓰기를 허용하는 RoleBinding은 admission 설치·활성 확인이 끝난 뒤에만 적용한다.
    priorities = {"ClusterRole": 0, "ClusterRoleBinding": 1,
                  "ValidatingAdmissionPolicy": 2, "ValidatingAdmissionPolicyBinding": 3,
                  "Role": 4, "RoleBinding": 5}
    return sorted(objects, key=lambda obj: priorities[obj["kind"]])


def kubeconfig(cluster, region):
    return {"apiVersion": "v1", "kind": "Config", "current-context": "operator-install",
            "clusters": [{"name": "eks", "cluster": {
                "server": cluster["endpoint"],
                "certificate-authority-data": cluster["certificateAuthority"]["data"]}}],
            "contexts": [{"name": "operator-install", "context": {"cluster": "eks", "user": "aws"}}],
            "users": [{"name": "aws", "user": {"exec": {
                "apiVersion": "client.authentication.k8s.io/v1beta1", "command": "aws",
                "args": ["eks", "get-token", "--cluster-name", cluster["name"], "--region", region],
                "env": [{"name": k, "value": ""} for k in
                        ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]]
            }}}]}


def install(objects, kubectl, sleep=time.sleep):
    def apply(obj, dry_run=False):
        args = [*kubectl, "apply", "--server-side", "--field-manager=terraform-operator-access", "-f", "-"]
        if dry_run:
            args.append("--dry-run=server")
        command(args, data=json.dumps(obj))

    for obj in objects:
        apply(obj, dry_run=True)
    for obj in objects:
        apply(obj)
        if obj["kind"] == "ValidatingAdmissionPolicy":
            for _ in range(30):
                status = json.loads(command([*kubectl, "get", "validatingadmissionpolicy",
                                             obj["metadata"]["name"], "-o", "json"]))
                if status.get("status", {}).get("observedGeneration", 0) >= status["metadata"]["generation"]:
                    warnings = status.get("status", {}).get("typeChecking", {}).get("expressionWarnings", [])
                    if not all(w["fieldRef"] == "spec.validations[12].expression" and
                               ("requests" in w["warning"] or "limits" in w["warning"]) for w in warnings):
                        raise RuntimeError("검토되지 않은 admission CEL 경고: 쓰기 권한 설치 중단")
                    break
                sleep(1)
            else:
                raise RuntimeError("admission 준비 시간 초과: 쓰기 권한 설치 중단")
        print(f"{obj['kind']}/{obj['metadata']['name']} 적용 확인", flush=True)


def main():
    name, region = os.environ["OPERATOR_CLUSTER"], os.environ["OPERATOR_REGION"]
    if not re.fullmatch(r"devoops-prod-eks-[abc]", name):
        raise ValueError("대상은 devoops-prod EKS A/B/C만 허용한다")
    cluster = json.loads(command(["aws", "eks", "describe-cluster", "--name", name,
                                  "--region", region, "--output", "json"], env=aws_environment()))["cluster"]
    if cluster["endpoint"] != os.environ["OPERATOR_ENDPOINT"] or cluster["certificateAuthority"]["data"] != os.environ["OPERATOR_CA"]:
        raise ValueError("Terraform과 실제 EKS endpoint/CA가 다르다. 새 계획으로 다시 실행한다")
    account = cluster["arn"].split(":")[4]
    if cluster["arn"] != f"arn:aws:eks:{region}:{account}:cluster/{name}" or cluster["status"] != "ACTIVE":
        raise ValueError("대상 ARN/ACTIVE 확인 실패")
    objects = manifests(account, os.environ["OPERATOR_FAULT_USERNAME"])
    with tempfile.TemporaryDirectory(prefix="eks-operator-access-") as directory:
        path = Path(directory) / "kubeconfig.json"
        path.write_text(json.dumps(kubeconfig(cluster, region)), encoding="utf-8")
        path.chmod(0o600)
        install(objects, ["kubectl", "--kubeconfig", str(path), "--request-timeout=20s"])


if __name__ == "__main__":
    main()
