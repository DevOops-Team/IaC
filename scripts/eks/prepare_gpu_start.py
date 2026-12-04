"""GPU 증설 전 읽기 전용 검사. 관리자·SA 토큰과 API 응답 본문은 출력하지 않는다."""
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile

import yaml


class Readiness:
    def __init__(self, profile, region, account, manager):
        self.profile, self.region, self.account = profile, region, account
        self.manager = str(Path(manager).expanduser())
        self.stop_tokens = {}
        self.stop_servers = {}
        self.direct = {k: v for k, v in os.environ.items()
                       if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}

    def command(self, args, body=None):
        result = subprocess.run(args, input=json.dumps(body) if body else None,
                                env=self.direct, capture_output=True, text=True, encoding="utf-8", timeout=60)
        if result.returncode:
            raise ValueError(f"GPU 준비 검사 실패: {args[0]}. 접속·인증·권한을 확인하세요")
        return result.stdout

    def aws(self, *args):
        return self.command(["aws", "--profile", self.profile, "--region", self.region,
                             *args, "--no-cli-pager"])

    def k(self, config, *args, body=None):
        output = [] if any(x.startswith("--raw=") for x in args) else ["-o", "json"]
        return json.loads(self.command(["kubectl", "--kubeconfig", str(config),
                                       "--request-timeout=20s", *args, *output], body))

    def get(self, config, kind, name, namespace):
        return self.k(config, "-n", namespace, "get", kind, name)

    def access(self, config, verb, resource, group="", namespace=""):
        attrs = dict(verb=verb, resource=resource, group=group, namespace=namespace)
        body = dict(apiVersion="authorization.k8s.io/v1", kind="SelfSubjectAccessReview",
                    spec=dict(resourceAttributes=attrs))
        return self.k(config, "create", "--raw=/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
                      "-f", "-", body=body)["status"].get("allowed", False)

    @staticmethod
    def require(value, message):
        if not value:
            raise ValueError("GPU 증설 보류: " + message)

    def credential(self, temp, alias, cluster, name, namespace, identity):
        secret = self.get(self.manager, "secret", name, namespace)
        data = {k: base64.b64decode(v).decode() for k, v in secret["data"].items()}
        if "kubeconfig" in data:
            try:
                config = yaml.safe_load(data["kubeconfig"])
            except yaml.YAMLError:
                raise ValueError("GPU 증설 보류: kubeconfig 형식 오류") from None
        else:
            config = dict(apiVersion="v1", kind="Config", clusters=[dict(name=alias, cluster={
                "server": data["server"], "certificate-authority-data": base64.b64encode(data["ca.crt"].encode()).decode()})],
                users=[dict(name="reader", user=dict(token=data["token"]))],
                contexts=[dict(name=alias, context=dict(cluster=alias, user="reader"))], **{"current-context": alias})
        self.require(len(config["clusters"]) == 1 and len(config["users"]) == 1, name + " 단일 신원 필요")
        endpoint = config["clusters"][0]["cluster"]
        self.require(endpoint["server"] == cluster["endpoint"] and
                     base64.b64decode(endpoint["certificate-authority-data"]) ==
                     base64.b64decode(cluster["certificateAuthority"]["data"]), name + " 이전 클러스터 자격증명")
        self.require(set(config["users"][0]["user"]) == {"token"}, name + " SA 토큰 필요")
        # 외부 exec·파일 참조를 실행하지 않도록 검증된 필드만 새 설정에 담는다.
        safe = dict(apiVersion="v1", kind="Config", clusters=[dict(name=alias, cluster={
            "server": cluster["endpoint"], "certificate-authority-data": cluster["certificateAuthority"]["data"]})],
            users=[dict(name="reader", user=config["users"][0]["user"])],
            contexts=[dict(name=alias, context=dict(cluster=alias, user="reader"))], **{"current-context": alias})
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if proxy:
            safe["clusters"][0]["cluster"]["proxy-url"] = proxy
        path = Path(temp) / (name + ".json")
        path.write_text(json.dumps(safe), encoding="utf-8");path.chmod(0o600)
        who = self.k(path, "create", "--raw=/apis/authentication.k8s.io/v1/selfsubjectreviews", "-f", "-",
                     body=dict(apiVersion="authentication.k8s.io/v1", kind="SelfSubjectReview"))
        self.require(who["status"]["userInfo"]["username"] == identity, name + " SA 신원 불일치")
        if name.startswith("recovery-worker-stop-"):
            self.stop_tokens[alias] = safe["users"][0]["user"]["token"]
            self.stop_servers[alias] = cluster["endpoint"]
        return path

    def recovery_pods(self, deployment, required):
        selector = ",".join(k + "=" + v for k, v in deployment["spec"]["selector"]["matchLabels"].items())
        pods = self.k(self.manager, "-n", "platform", "get", "pods", "-l", selector)["items"]
        active = [p for p in pods if not p["metadata"].get("deletionTimestamp") and
                  p.get("status", {}).get("phase") == "Running" and
                  p.get("status", {}).get("containerStatuses") and
                  all(c.get("ready", False) for c in p["status"]["containerStatuses"])]
        self.require(len(active) >= required, "복구 컨트롤러 Ready")
        for pod in active:
            prefix = ["kubectl", "--kubeconfig", self.manager, "--request-timeout=20s",
                      "-n", "platform", "exec", pod["metadata"]["name"], "-c", "controller", "--", "cat"]
            for alias, expected in self.stop_tokens.items():
                actual = self.command(prefix + ["/var/run/worker-stop/" + alias + "/token"])
                self.require(actual == expected, "복구 컨트롤러 새 토큰 마운트 대기: " + alias)
            # initContainer가 만든 별도 스냅샷은 Secret 갱신만으로 재생성되지 않는다.
            # 원문·JSON 파싱 오류에는 비밀값이 포함될 수 있어 출력하지 않는다.
            raw = self.command(prefix + ["/etc/recovery/config.json"])
            try:
                rendered = json.loads(raw)
                stop = rendered["worker_stop_input"]
                self.require(stop["enabled"] is True, "복구 컨트롤러 종료 조회 비활성")
                workers = stop["workers"]
                self.require(isinstance(workers, dict), "복구 컨트롤러 워커 설정 형식")
                for alias, expected in self.stop_servers.items():
                    self.require(workers[alias]["server"] == expected,
                                 "복구 컨트롤러 실행 설정이 현재 EKS 주소와 다릅니다: " + alias +
                                 ". Vault/VSO 동기화 후 recovery-controller 롤아웃·재검사 필요")
            except (ValueError, KeyError, TypeError) as error:
                if isinstance(error, ValueError) and str(error).startswith("GPU 증설 보류:"):
                    raise
                raise ValueError("GPU 증설 보류: 복구 컨트롤러 실행 설정을 읽을 수 없습니다. "
                                 "설정 생성·롤아웃 후 재검사 필요") from None
        print("복구 컨트롤러: Ready Pod 전체의 새 토큰·실제 EKS 주소 검사 통과", flush=True)

    def check(self, outputs, aliases):
        names = outputs["cluster_names"]["value"]
        with tempfile.TemporaryDirectory(prefix="devoops-gpu-ready-") as temp:
            for key in aliases:
                alias, name = "eks-" + key, names[key]
                cluster = json.loads(self.aws("eks", "describe-cluster", "--name", name, "--output", "json"))["cluster"]
                self.require(cluster["status"] == "ACTIVE" and cluster["arn"] ==
                             f"arn:aws:eks:{self.region}:{self.account}:cluster/{name}", alias + " AWS 신원·ACTIVE")
                admin = Path(temp) / (alias + "-admin")
                args = ["eks", "update-kubeconfig", "--name", name, "--kubeconfig", str(admin)]
                proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
                if proxy:
                    args += ["--proxy-url", proxy]
                self.aws(*args);admin.chmod(0o600)
                nodes = self.k(admin, "get", "nodes")["items"]
                self.require(any(n["metadata"]["labels"].get("eks.amazonaws.com/nodegroup") == name + "-cpu" and
                                 any(c["type"] == "Ready" and c["status"] == "True" for c in n["status"]["conditions"])
                                 for n in nodes), alias + " CPU Ready")
                for ns, dep in [("kube-system", "coredns"), ("kueue-system", "kueue-controller-manager"),
                                ("jobset-system", "jobset-controller")]:
                    d = self.get(admin, "deployment", dep, ns)
                    self.require(d.get("status", {}).get("availableReplicas", 0) >= 1, alias + "/" + dep)
                for component in ("scheduling", "monitoring"):
                    app = self.get(self.manager, "application.argoproj.io", f"gpu-eks-{component}-{alias}", "argocd")
                    self.require(app["spec"]["destination"].get("name") == alias and
                                 app.get("status", {}).get("sync", {}).get("status") == "Synced", alias + " Argo " + component)
                    if component == "scheduling":
                        self.require(app["status"].get("health", {}).get("status") == "Healthy", alias + " scheduling Healthy")
                mk = self.k(self.manager, "get", "multikueuecluster", alias)
                self.require(any(c["type"] == "Active" and c["status"] == "True"
                                 for c in mk.get("status", {}).get("conditions", [])), alias + " MultiKueue 연결")
                for suffix, ns, identity, checks in [
                    ("-kubeconfig", "kueue-system", "system:serviceaccount:kueue-system:multikueue-sa",
                     [("create", "jobsets", "jobset.x-k8s.io", "training", True)]),
                    ("-relocator-kubeconfig", "kueue-system", "system:serviceaccount:kueue-system:relocator",
                     [("patch", "nodes", "", "", True), ("list", "pods", "", "training", False)]),
                    (None, "platform", "system:serviceaccount:training:recovery-worker-stop",
                     [("get", "jobsets", "jobset.x-k8s.io", "training", True),
                      ("list", "workloads", "kueue.x-k8s.io", "training", True),
                      ("list", "pods", "", "training", True), ("patch", "nodes", "", "", False),
                      ("get", "secrets", "", "training", False)])]:
                    secret = alias + suffix if suffix else "recovery-worker-stop-" + alias
                    config = self.credential(temp, alias, cluster, secret, ns, identity)
                    for verb, resource, group, namespace, allowed in checks:
                        self.require(self.access(config, verb, resource, group, namespace) == allowed,
                                     secret + " 권한 검증")
                print(alias + ": CPU·GitOps·MultiKueue·새 자격증명 준비 검사 통과", flush=True)
            for dep in ("dispatcher", "recovery-controller", "relocator"):
                d = self.get(self.manager, "deployment", dep, "platform")
                required = max(1, d["spec"].get("replicas", 1))
                self.require(d.get("status", {}).get("availableReplicas", 0) >= required, "관리 " + dep)
                if dep == "recovery-controller":
                    self.recovery_pods(d, required)
