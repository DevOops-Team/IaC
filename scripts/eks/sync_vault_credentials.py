"""GPU-403: validated EKS identities → Vault CAS → VSO. Never write manager Secret data."""
import base64
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import tempfile
import time
from urllib.parse import urlsplit

from prepare_gpu_start import Readiness


class Vault:
    def __init__(self):
        url = urlsplit(os.environ.get("VAULT_ADDR", ""))
        self.token = os.environ.get("VAULT_TOKEN", "").strip()
        if any(ord(c) < 32 or ord(c) == 127 for c in self.token):
            raise ValueError("Vault 토큰 형식 오류")
        ca = os.environ.get("VAULT_CACERT", "")
        if (url.scheme != "https" or not url.hostname or url.username or url.password or
                url.path not in ("", "/") or url.query or url.fragment or not ca):
            raise ValueError("VAULT_ADDR(HTTPS), VAULT_CACERT와 Vault 인증을 설정하세요")
        self.host, self.port = url.hostname, url.port or 8200
        self.tls_name = os.environ.get("VAULT_TLS_SERVER_NAME") or self.host
        try:
            self.context = ssl.create_default_context(cafile=os.path.expanduser(ca))
        except OSError:
            raise ValueError("Vault CA 파일을 읽을 수 없습니다. 현재 HA CA 경로·권한을 확인하세요") from None
        if not self.token:
            root = Path.home() / ".devoops/vault-eks-sync"
            role_file = Path(os.environ.get("VAULT_EKS_ROLE_ID_FILE", root / "role-id"))
            secret_file = Path(os.environ.get("VAULT_EKS_SECRET_ID_FILE", root / "secret-id"))
            try:
                info = secret_file.stat()
                if info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError("AppRole SecretID 파일은 본인 소유·0600이어야 합니다")
                role, secret = role_file.read_text().strip(), secret_file.read_text().strip()
            except OSError:
                raise ValueError("제한된 VAULT_TOKEN 또는 ~/.devoops/vault-eks-sync/{role-id,secret-id}가 필요합니다") from None
            if not role or not secret:
                raise ValueError("AppRole 인증 파일이 비었습니다")
            self.token = self.request("POST", "auth/eks-sync/login", {"role_id": role, "secret_id": secret})["auth"]["client_token"]
            if not self.token or any(ord(c) < 32 or ord(c) == 127 for c in self.token):
                raise ValueError("Vault 로그인 토큰 형식 오류")

    def request(self, method, path, body=None, missing=False):
        # AWS/Kubernetes SOCKS 환경변수를 Vault에 적용하지 않는다. IP 접속도 SNI·CA 검증 유지.
        connection = http.client.HTTPSConnection(self.host, self.port, timeout=20, context=self.context)
        try:
            raw = socket.create_connection((self.host, self.port), timeout=20)
            try:
                connection.sock = self.context.wrap_socket(raw, server_hostname=self.tls_name)
            except Exception:
                raw.close()
                raise
            headers = {"Content-Type": "application/json"}
            if self.token:
                headers["X-Vault-Token"] = self.token
            if os.environ.get("VAULT_NAMESPACE"):
                headers["X-Vault-Namespace"] = os.environ["VAULT_NAMESPACE"]
            connection.request(method, "/v1/" + path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            data = response.read()
            if response.status == 404 and missing:
                return None
            if response.status not in (200, 204):
                raise ValueError(f"Vault {method} 실패(HTTP {response.status}). CAS 충돌·권한·경로를 확인하세요")
            return json.loads(data) if data else None
        except (OSError, http.client.HTTPException, json.JSONDecodeError):
            raise ValueError("Vault TLS·접속·응답 오류. 비밀값은 출력하지 않았습니다") from None
        finally:
            connection.close()

    def read(self, path):
        metadata = self.request("GET", "devoops/metadata/" + path, missing=True)
        if metadata is None:
            return 0, None
        version = metadata["data"]["current_version"]
        result = self.request("GET", "devoops/data/" + path, missing=True)
        if result is None:
            return version, None
        # Concurrent mutation between metadata and data must not become an unguarded write.
        if result["data"]["metadata"]["version"] != version:
            raise ValueError("Vault 버전이 조회 중 변경되었습니다. 최신 원본을 확인하고 다시 실행하세요")
        return version, result["data"]["data"]

    def update(self, path, values):
        version, current = self.read(path)
        if current != values:
            self.request("POST", "devoops/data/" + path, {"options": {"cas": version}, "data": values})
        if self.read(path)[1] != values:
            raise ValueError("Vault 갱신 후 원본 불일치. GPU 시작을 중단합니다")


def retry(check, description, timeout=300):
    deadline = time.monotonic() + timeout
    while True:
        try:
            if check():
                return
        except (ValueError, KeyError, TypeError):
            pass
        if time.monotonic() >= deadline:
            raise ValueError(description + " 대기 만료. 펜싱을 유지하고 원인을 확인하세요")
        time.sleep(5)


class Sync:
    def __init__(self, profile, region, account, manager, vault=None):
        self.reader = Readiness(profile, region, account, manager)
        self.vault = vault if vault is not None else Vault()

    def sources(self, outputs, temp):
        """Validate ALL selected credentials against current EKS before the first Vault write."""
        r = self.reader
        selected = outputs["vault_worker_credentials"]["value"]
        names = outputs["cluster_names"]["value"]
        r.require(bool(selected) and set(selected) == set(names) and set(names) <= set("abc"),
                  "Terraform 등록 클러스터 집합")
        targets = []
        for key, source in sorted(selected.items()):
            alias, name = "eks-" + key, names[key]
            cluster = json.loads(r.aws("eks", "describe-cluster", "--name", name, "--output", "json"))["cluster"]
            r.require(cluster["status"] == "ACTIVE" and cluster["arn"] ==
                      f"arn:aws:eks:{r.region}:{r.account}:cluster/{name}", alias + " AWS 신원")
            r.require(source["server"] == cluster["endpoint"] and
                      source["ca_data"] == cluster["certificateAuthority"]["data"], alias + " Terraform EKS 주소·CA")
            admin = Path(temp) / (alias + "-admin")
            args = ["eks", "update-kubeconfig", "--name", name, "--kubeconfig", str(admin)]
            proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            if proxy:
                args += ["--proxy-url", proxy]
            r.aws(*args)
            admin.chmod(0o600)
            def scheduling_ready():
                app = r.get(r.manager, "application.argoproj.io", "gpu-eks-scheduling-" + alias, "argocd")
                return (app["spec"]["destination"].get("name") == alias and
                        app.get("status", {}).get("sync", {}).get("status") == "Synced" and
                        app.get("status", {}).get("health", {}).get("status") == "Healthy")
            retry(scheduling_ready, alias + " GitOps scheduling")
            # GitOps owns this SA/Role/Binding. Do not introduce a second RBAC writer.
            retry(lambda: r.get(admin, "serviceaccount", "recovery-worker-stop", "training"), alias + " GitOps 종료조회 SA")
            token_secret = {"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/service-account-token",
                            "metadata": {"name": "recovery-worker-stop-token", "namespace": "training",
                                         "annotations": {"kubernetes.io/service-account.name": "recovery-worker-stop"}}}
            r.k(admin, "apply", "-f", "-", body=token_secret)
            def token_ready():
                data = r.get(admin, "secret", "recovery-worker-stop-token", "training").get("data", {})
                return data.get("token") and data.get("ca.crt")
            retry(token_ready, alias + " 종료조회 토큰", timeout=60)
            data = r.get(admin, "secret", "recovery-worker-stop-token", "training")["data"]
            r.require(data["ca.crt"] == cluster["certificateAuthority"]["data"], alias + " 종료조회 토큰 CA")
            stop = {"server": source["server"], "ca.crt": base64.b64decode(data["ca.crt"], validate=True).decode(),
                    "token": base64.b64decode(data["token"], validate=True).decode()}
            r.require(set(source["kubeconfigs"]) == {alias + "-kubeconfig", alias + "-relocator-kubeconfig"}, alias + " kubeconfig 집합")
            for suffix, identity in [("-kubeconfig", "multikueue-sa"), ("-relocator-kubeconfig", "relocator")]:
                secret = alias + suffix
                values = {"kubeconfig": source["kubeconfigs"][secret]}
                path = r.credential_values(temp, alias, cluster, secret, values,
                                           "system:serviceaccount:kueue-system:" + identity)
                checks = [("get", "nodes", "", "", True), ("get", "secrets", "", "training", False)]
                if identity == "relocator":
                    checks += [("patch", "nodes", "", "", True), ("list", "pods", "", "training", False)]
                else:
                    checks += [("create", "jobsets", "jobset.x-k8s.io", "training", True)]
                for verb, resource, group, namespace, allowed in checks:
                    r.require(r.access(path, verb, resource, group, namespace) == allowed, secret + " 권한")
                r.k(path, "get", "nodes")
                targets.append(("kueue-system", secret, values))
            secret = "recovery-worker-stop-" + alias
            path = r.credential_values(temp, alias, cluster, secret, stop,
                                       "system:serviceaccount:training:recovery-worker-stop")
            for verb, resource, group, namespace, allowed in [
                    ("get", "jobsets", "jobset.x-k8s.io", "training", True),
                    ("list", "pods", "", "training", True),
                    ("list", "workloads", "kueue.x-k8s.io", "training", True),
                    ("get", "secrets", "", "training", False), ("patch", "nodes", "", "", False),
                    ("list", "pods", "", "default", False), ("delete", "pods", "", "training", False)]:
                r.require(r.access(path, verb, resource, group, namespace) == allowed, secret + " 권한")
            r.k(path, "-n", "training", "get", "pods")
            r.k(path, "-n", "training", "get", "workloads.kueue.x-k8s.io")
            targets.append(("platform", secret, stop))
        return targets

    def reflected(self, ns, name, values):
        r = self.reader
        vss = r.get(r.manager, "vaultstaticsecret", name + "-sync", ns)
        spec = vss["spec"]
        r.require(spec["mount"] == "devoops" and spec["type"] == "kv-v2" and
                  spec["path"] == f"onprem/{ns}/{name}" and spec["destination"]["name"] == name,
                  name + " VSO 목적지·원본 경로")
        ready = any(c["type"] == "Ready" and c["status"] == "True" for c in vss.get("status", {}).get("conditions", []))
        secret = r.get(r.manager, "secret", name, ns)
        actual = {k: base64.b64decode(v, validate=True).decode() for k, v in secret.get("data", {}).items()}
        return ready and actual == values

    def run(self, outputs):
        with tempfile.TemporaryDirectory(prefix="devoops-vault-sync-") as temp:
            targets = self.sources(outputs, temp)
            for ns, name, values in targets:
                self.vault.update(f"onprem/{ns}/{name}", values)
                print(name + ": Vault 원본 일치 (비밀값 비출력)", flush=True)
            for ns, name, values in targets:
                retry(lambda: self.reflected(ns, name, values), name + " VSO 반영")
            # Detect another writer during the VSO wait, instead of proceeding with a mixed generation.
            for ns, name, values in targets:
                self.reader.require(self.vault.read(f"onprem/{ns}/{name}")[1] == values and
                                    self.reflected(ns, name, values), name + " 원본 ↔ Vault ↔ Secret 최종 대조")
            aliases = sorted(outputs["cluster_names"]["value"])
            for key in aliases:
                def connected():
                    mk = self.reader.k(self.reader.manager, "get", "multikueuecluster", "eks-" + key)
                    return any(c["type"] == "Active" and c["status"] == "True"
                               for c in mk.get("status", {}).get("conditions", []))
                retry(connected, "eks-" + key + " MultiKueue Active")
            dep = self.reader.get(self.reader.manager, "deployment", "recovery-controller", "platform")
            retry(lambda: self._controller_ready(dep), "복구 컨트롤러 마운트·실제 종료조회")
            print("선택한 EKS 전체: 원본·Vault·Secret·MultiKueue·복컨 종료조회 통과", flush=True)

    def _controller_ready(self, deployment):
        self.reader.recovery_pods(deployment, max(1, deployment["spec"].get("replicas", 1)))
        return True
