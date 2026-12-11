"""내부망 EKS 켜기 · 끄기 웹 (GPU-414).

버튼을 누르면 같은 네임스페이스에 Job을 하나 만들고, Job이 runner.sh로 terraform/run.sh를 실행한다.
이 웹은 AWS · Vault 자격 증명을 갖지 않는다. 권한은 Job 생성 · 조회 · 로그와 MultiKueueCluster 조회뿐이다.

환경 변수
  NAMESPACE        Job을 만들 네임스페이스 (기본 infra-runner)
  JOB_TEMPLATE     Job 템플릿 YAML 경로 (Gitops ConfigMap, 기본 /etc/eks-switch/job.yaml)
  RUNNER_IMAGE     템플릿의 runner 컨테이너 이미지를 이것으로 바꾼다 (비우면 템플릿 그대로)
  LISTEN           host:port (기본 0.0.0.0:8080)
"""
from __future__ import annotations

import copy
import html
import json
import os
import re
import secrets

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import yaml

APP_LABEL = "devoops.site/eks-switch"
# annotation 키는 <접두어>/<이름> 하나의 / 만 허용된다 (devoops.site/eks-switch/x는 422로 거부됨)
ANN = "eks-switch.devoops.site"
ACTIONS = ("on", "off")
TOPOLOGIES = ("spot", "ondemand")
CLUSTERS = ("eks-a", "eks-b", "eks-c")
JOB_NAME = re.compile(r"^eks-(on|off)-[0-9]{8}-[0-9]{6}-[a-z0-9]{4}$")
LOG_LINES = 400


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def validate_request(form: dict) -> tuple[str, int, str]:
    """폼에서 action · cluster_count · topology만 받는다. 그 밖의 값은 무시하고, 잘못된 값은 ValueError."""
    action = form.get("action", "")
    if action not in ACTIONS:
        raise ValueError("action은 on 또는 off")
    try:
        count = int(form.get("cluster_count", "2"))
    except ValueError:
        raise ValueError("cluster_count는 1~3") from None
    if count not in (1, 2, 3):
        raise ValueError("cluster_count는 1~3")
    topology = form.get("topology", "spot")
    if topology not in TOPOLOGIES:
        raise ValueError("topology는 spot 또는 ondemand")
    return action, count, topology


def job_is_active(job: dict) -> bool:
    status = job.get("status") or {}
    if status.get("active"):
        return True
    done = {c.get("type") for c in status.get("conditions") or [] if c.get("status") == "True"}
    return not ({"Complete", "Failed"} & done)


def job_state(job: dict) -> str:
    status = job.get("status") or {}
    for c in status.get("conditions") or []:
        if c.get("status") == "True" and c.get("type") in ("Complete", "Failed"):
            return "성공" if c["type"] == "Complete" else "실패"
    return "실행 중" if status.get("active") else "대기"


def build_job(template: dict, action: str, count: int, topology: str, requested_by: str,
              image: str = "", now: datetime | None = None) -> dict:
    """템플릿에 이름 · 라벨 · 실행 값만 넣는다. 볼륨 · 자격 증명 · 서비스 계정은 템플릿(Gitops)이 정한다."""
    now = now or utcnow()
    job = copy.deepcopy(template)
    name = f"eks-{action}-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    meta = job.setdefault("metadata", {})
    meta["name"] = name
    meta.pop("generateName", None)
    labels = meta.setdefault("labels", {})
    labels[APP_LABEL] = "run"
    labels[f"{APP_LABEL}-action"] = action
    meta.setdefault("annotations", {}).update({
        f"{ANN}/requested-by": requested_by[:63],
        f"{ANN}/cluster-count": str(count),
        f"{ANN}/topology": topology,
    })
    spec = job.setdefault("spec", {})
    spec["parallelism"] = 1
    spec["completions"] = 1
    spec["backoffLimit"] = 0          # 실패하면 사람이 상태를 보고 다시 누른다 (terraform 반쯤 진행 상태에서 자동 재시도 금지)
    pod = spec.setdefault("template", {})
    pod.setdefault("metadata", {}).setdefault("labels", {})[APP_LABEL] = "run"
    containers = pod.setdefault("spec", {}).get("containers") or []
    runner = next((c for c in containers if c.get("name") == "runner"), None)
    if runner is None:
        raise ValueError("Job 템플릿에 이름이 runner인 컨테이너가 없음")
    if image:
        runner["image"] = image
    env = [e for e in runner.get("env") or [] if e.get("name") not in ("ACTION", "CLUSTER_COUNT", "TOPOLOGY")]
    env += [{"name": "ACTION", "value": action},
            {"name": "CLUSTER_COUNT", "value": str(count)},
            {"name": "TOPOLOGY", "value": topology}]
    runner["env"] = env
    return job


def cluster_rows(items: list[dict]) -> list[dict]:
    by_name = {i["metadata"]["name"]: i for i in items}
    rows = []
    for name in CLUSTERS:
        mkc = by_name.get(name)
        if mkc is None:
            rows.append({"name": name, "registered": False, "active": False, "fenced": False})
            continue
        labels = mkc["metadata"].get("labels") or {}
        active = any(c.get("type") == "Active" and c.get("status") == "True"
                     for c in (mkc.get("status") or {}).get("conditions") or [])
        rows.append({"name": name, "registered": True, "active": active,
                     "fenced": labels.get("devoops/fenced") == "true"})
    return rows


class Kube:
    """kubernetes 파이썬 클라이언트를 얇게 감싼다 (테스트에서 바꿔 끼운다)."""

    def __init__(self, namespace: str):
        from kubernetes import client, config
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self.ns = namespace
        self.batch = client.BatchV1Api()
        self.core = client.CoreV1Api()
        self.custom = client.CustomObjectsApi()
        self.api = client.ApiClient()

    def jobs(self) -> list[dict]:
        res = self.batch.list_namespaced_job(self.ns, label_selector=f"{APP_LABEL}=run")
        return [self.api.sanitize_for_serialization(j) for j in res.items]

    def create_job(self, job: dict) -> None:
        self.batch.create_namespaced_job(self.ns, job)

    def job(self, name: str) -> dict:
        return self.api.sanitize_for_serialization(self.batch.read_namespaced_job(name, self.ns))

    def log(self, name: str) -> str:
        pods = self.core.list_namespaced_pod(self.ns, label_selector=f"job-name={name}").items
        if not pods:
            return "(아직 Pod가 없음)"
        pod = sorted(pods, key=lambda p: p.metadata.creation_timestamp)[-1]
        try:
            return self.core.read_namespaced_pod_log(pod.metadata.name, self.ns, container="runner",
                                                     tail_lines=LOG_LINES)
        except Exception as exc:  # 컨테이너 시작 전 등
            return f"(로그를 아직 읽을 수 없음: {getattr(exc, 'reason', exc)})"

    def clusters(self) -> list[dict]:
        try:
            res = self.custom.list_cluster_custom_object("kueue.x-k8s.io", "v1beta2", "multikueueclusters")
        except Exception:
            res = self.custom.list_cluster_custom_object("kueue.x-k8s.io", "v1beta1", "multikueueclusters")
        return cluster_rows(res.get("items") or [])


class App:
    def __init__(self, kube, template: dict, image: str = ""):
        self.kube = kube
        self.template = template
        self.image = image

    def sorted_jobs(self) -> list[dict]:
        return sorted(self.kube.jobs(), key=lambda j: j["metadata"].get("creationTimestamp") or "", reverse=True)

    def active_job(self) -> dict | None:
        return next((j for j in self.sorted_jobs() if job_is_active(j)), None)

    def start(self, form: dict, requested_by: str) -> str:
        action, count, topology = validate_request(form)
        running = self.active_job()
        if running:
            raise RuntimeError(f"이미 실행 중: {running['metadata']['name']}")
        job = build_job(self.template, action, count, topology, requested_by, self.image)
        self.kube.create_job(job)
        return job["metadata"]["name"]


# ---------------------------------------------------------------- HTML
PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{refresh}<title>EKS 켜기 · 끄기</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;color:#111}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left}}
pre{{background:#111;color:#ddd;padding:1rem;overflow:auto;max-height:60vh;font-size:12px}}
.on{{color:#0a7d22}}.off{{color:#888}}.warn{{color:#b45309}}.err{{color:#b91c1c}}
form{{display:inline-block;margin-right:1rem;padding:.8rem;border:1px solid #ddd;border-radius:6px}}
button{{font-size:15px;padding:.3rem 1rem}}</style></head><body>{body}</body></html>"""


def esc(v) -> str:
    return html.escape(str(v))


def render_index(clusters: list[dict], jobs: list[dict], message: str = "") -> str:
    running = next((j for j in jobs if job_is_active(j)), None)
    rows = "".join(
        f"<tr><td>{esc(c['name'])}</td>"
        f"<td class='{'on' if c['active'] else 'off'}'>{'켜짐 (Active)' if c['active'] else ('등록됨 · 연결 안 됨' if c['registered'] else '꺼짐')}</td>"
        f"<td class='{'warn' if c['fenced'] else ''}'>{'펜싱됨' if c['fenced'] else '-'}</td></tr>"
        for c in clusters)
    disabled = " disabled" if running else ""
    opts = "".join(f"<option value='{n}'{' selected' if n == 2 else ''}>{n} (A{'/B' if n > 1 else ''}{'/C' if n > 2 else ''})</option>"
                   for n in (1, 2, 3))
    forms = (
        f"<form method=post action=/run onsubmit=\"return confirm('base 네트워크 + EKS를 켭니다. GPU 과금이 시작됩니다.')\">"
        f"<input type=hidden name=action value=on><b>켜기</b><br>클러스터 <select name=cluster_count>{opts}</select> "
        f"구매 <select name=topology><option>spot</option><option>ondemand</option></select><br>"
        f"<small>학습 4 + 예비 1 / 클러스터</small><br><button{disabled}>켜기</button></form>"
        f"<form method=post action=/run onsubmit=\"return confirm('펜싱 뒤 EKS와 네트워크를 지웁니다. 학습 중인 잡이 있으면 멈춥니다.')\">"
        f"<input type=hidden name=action value=off><b>끄기</b><br>클러스터 <select name=cluster_count>{opts}</select>"
        f"<input type=hidden name=topology value=spot><br><small>펜싱 → EKS 삭제 → 네트워크 삭제</small><br>"
        f"<button{disabled}>끄기</button></form>")
    hist = "".join(
        f"<tr><td><a href='/jobs/{esc(j['metadata']['name'])}'>{esc(j['metadata']['name'])}</a></td>"
        f"<td>{esc(job_state(j))}</td>"
        f"<td>{esc((j['metadata'].get('annotations') or {}).get(ANN + '/requested-by', '-'))}</td></tr>"
        for j in jobs[:20])
    note = f"<p class=err>{esc(message)}</p>" if message else ""
    busy = (f"<p class=warn>실행 중: <a href='/jobs/{esc(running['metadata']['name'])}'>"
            f"{esc(running['metadata']['name'])}</a> — 끝날 때까지 버튼이 잠깁니다.</p>") if running else ""
    body = (f"<h1>EKS 켜기 · 끄기</h1>{note}{busy}"
            f"<h2>클러스터</h2><table><tr><th>이름</th><th>상태</th><th>펜싱</th></tr>{rows}</table>"
            f"<h2>실행</h2>{forms}"
            f"<h2>기록</h2><table><tr><th>Job</th><th>결과</th><th>요청</th></tr>{hist or '<tr><td colspan=3>없음</td></tr>'}</table>")
    return PAGE.format(refresh="<meta http-equiv=refresh content=15>" if running else "", body=body)


def render_job(job: dict, log: str) -> str:
    active = job_is_active(job)
    ann = job["metadata"].get("annotations") or {}
    body = (f"<p><a href='/'>← 처음으로</a></p><h1>{esc(job['metadata']['name'])}</h1>"
            f"<p>결과 <b>{esc(job_state(job))}</b> · 클러스터 {esc(ann.get(ANN + '/cluster-count', '-'))}"
            f" · {esc(ann.get(ANN + '/topology', '-'))} · 요청 {esc(ann.get(ANN + '/requested-by', '-'))}</p>"
            f"<pre>{esc(log)}</pre>")
    return PAGE.format(refresh="<meta http-equiv=refresh content=5>" if active else "", body=body)


# ---------------------------------------------------------------- HTTP
def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "eks-switch"

        def log_message(self, fmt, *args):
            print(f"{self.address_string()} {fmt % args}", flush=True)

        def send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8", headers=None):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def same_origin(self) -> bool:
            """다른 사이트의 폼이 버튼을 대신 누르지 못하게 Origin(없으면 Referer)의 host가 이 요청 Host와 같아야 한다."""
            host = self.headers.get("Host", "")
            src = self.headers.get("Origin") or self.headers.get("Referer") or ""
            return bool(host) and urlsplit(src).netloc == host

        def do_GET(self):
            path = urlsplit(self.path).path
            try:
                if path == "/healthz":
                    return self.send(200, "ok", "text/plain")
                if path == "/":
                    return self.send(200, render_index(app.kube.clusters(), app.sorted_jobs()))
                if path == "/api/status":
                    jobs = app.sorted_jobs()
                    return self.send(200, json.dumps({
                        "clusters": app.kube.clusters(),
                        "running": next((j["metadata"]["name"] for j in jobs if job_is_active(j)), None),
                        "jobs": [{"name": j["metadata"]["name"], "state": job_state(j)} for j in jobs[:20]],
                    }, ensure_ascii=False), "application/json")
                if path.startswith("/jobs/"):
                    name = path[len("/jobs/"):]
                    if not JOB_NAME.match(name):
                        return self.send(404, "없는 Job")
                    return self.send(200, render_job(app.kube.job(name), app.kube.log(name)))
                self.send(404, "없음", "text/plain")
            except Exception as exc:
                self.send(500, f"오류: {esc(exc)}", "text/plain; charset=utf-8")

        def do_POST(self):
            if urlsplit(self.path).path != "/run":
                return self.send(404, "없음", "text/plain")
            if not self.same_origin():
                return self.send(403, "다른 출처의 요청", "text/plain; charset=utf-8")
            size = min(int(self.headers.get("Content-Length") or 0), 4096)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode()).items()}
            who = self.headers.get("Tailscale-User-Login") or self.client_address[0]
            try:
                name = app.start(form, who)
            except (ValueError, RuntimeError) as exc:
                return self.send(409, render_index(app.kube.clusters(), app.sorted_jobs(), str(exc)))
            except Exception as exc:          # API 거부 등: 연결을 끊지 말고 이유를 보여준다
                print(f"{utcnow():%FT%TZ} start failed by {who}: {exc}", flush=True)
                return self.send(500, f"Job을 만들지 못함: {esc(str(exc)[:2000])}", "text/plain; charset=utf-8")
            print(f"{utcnow():%FT%TZ} start {name} by {who} form={form}", flush=True)
            self.send(303, "", headers={"Location": f"/jobs/{name}"})

    return Handler


def main():
    ns = os.environ.get("NAMESPACE", "infra-runner")
    with open(os.environ.get("JOB_TEMPLATE", "/etc/eks-switch/job.yaml")) as f:
        template = yaml.safe_load(f)
    app = App(Kube(ns), template, os.environ.get("RUNNER_IMAGE", ""))
    host, _, port = os.environ.get("LISTEN", "0.0.0.0:8080").rpartition(":")
    print(f"eks-switch listen {host}:{port} namespace={ns}", flush=True)
    ThreadingHTTPServer((host, int(port)), make_handler(app)).serve_forever()


if __name__ == "__main__":
    main()
