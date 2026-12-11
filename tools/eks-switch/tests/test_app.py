"""eks-switch 웹 로직 시험 (GPU-414). 클러스터 접속 없이 가짜 Kube로 돈다."""
import sys
import threading
import re
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as A  # noqa: E402

TEMPLATE = {
    "apiVersion": "batch/v1", "kind": "Job",
    "metadata": {"namespace": "infra-runner", "labels": {"team": "devoops"}},
    "spec": {"template": {"spec": {
        "serviceAccountName": "eks-runner",
        "containers": [{"name": "runner", "image": "ghcr.io/devoops-team/eks-switch:old",
                        "env": [{"name": "ACTION", "value": "x"}, {"name": "VAULT_ADDR", "value": "https://v"}]}],
    }}},
}


def job(name, active=0, cond=None, ts="2026-12-10T00:00:00Z"):
    return {"metadata": {"name": name, "creationTimestamp": ts, "annotations": {}},
            "status": {"active": active, "conditions": [{"type": cond, "status": "True"}] if cond else []}}


class FakeKube:
    def __init__(self, jobs=None):
        self._jobs = list(jobs or [])
        self.created = []

    def jobs(self):
        return list(self._jobs)

    def create_job(self, j):
        self.created.append(j)
        self._jobs.append({**j, "status": {"active": 1}})

    def job(self, name):
        return next(j for j in self._jobs if j["metadata"]["name"] == name)

    def log(self, name):
        return "<script>x</script> 로그"

    def clusters(self):
        return A.cluster_rows([])


class ValidateTest(unittest.TestCase):
    def test_accepts_only_known_values(self):
        self.assertEqual(A.validate_request({"action": "on", "cluster_count": "2", "topology": "spot"}), ("on", 2, "spot"))
        self.assertEqual(A.validate_request({"action": "off"}), ("off", 2, "spot"))
        for bad in ({"action": "destroy"}, {"action": "on", "cluster_count": "4"},
                    {"action": "on", "cluster_count": "x"}, {"action": "on", "topology": "full"}):
            with self.assertRaises(ValueError):
                A.validate_request(bad)


class BuildJobTest(unittest.TestCase):
    def test_sets_only_run_values(self):
        now = datetime(2026, 12, 10, 1, 2, 3, tzinfo=timezone.utc)
        j = A.build_job(TEMPLATE, "on", 2, "spot", "chan@tailnet", image="ghcr.io/x@sha256:1", now=now)
        self.assertRegex(j["metadata"]["name"], A.JOB_NAME)
        self.assertTrue(j["metadata"]["name"].startswith("eks-on-20261210-010203-"))
        self.assertEqual(j["spec"]["backoffLimit"], 0)
        runner = j["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(runner["image"], "ghcr.io/x@sha256:1")
        env = {e["name"]: e["value"] for e in runner["env"]}
        self.assertEqual(env, {"ACTION": "on", "CLUSTER_COUNT": "2", "TOPOLOGY": "spot", "VAULT_ADDR": "https://v"})
        self.assertEqual(j["spec"]["template"]["spec"]["serviceAccountName"], "eks-runner")
        # 템플릿 원본은 그대로
        self.assertEqual(TEMPLATE["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"], "x")

    def test_metadata_keys_are_valid_kubernetes_keys(self):
        # 실제 API는 키에 / 가 둘 이상이면 422로 거부한다 (12/11 버튼 클릭 실패)
        key = re.compile(r"^([a-z0-9]([-a-z0-9.]*[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$")
        j = A.build_job(TEMPLATE, "on", 2, "spot", "tester")
        keys = list(j["metadata"]["annotations"]) + list(j["metadata"]["labels"]) \
            + list(j["spec"]["template"]["metadata"]["labels"])
        for k in keys:
            self.assertRegex(k, key)
            self.assertLessEqual(len(k.split("/")[-1]), 63)

    def test_requires_runner_container(self):
        bad = {"spec": {"template": {"spec": {"containers": [{"name": "other"}]}}}}
        with self.assertRaises(ValueError):
            A.build_job(bad, "off", 1, "spot", "x")


class StateTest(unittest.TestCase):
    def test_active_and_state(self):
        self.assertTrue(A.job_is_active(job("a", active=1)))
        self.assertTrue(A.job_is_active(job("a")))            # 아직 Pod 전
        self.assertFalse(A.job_is_active(job("a", cond="Complete")))
        self.assertFalse(A.job_is_active(job("a", cond="Failed")))
        self.assertEqual(A.job_state(job("a", cond="Failed")), "실패")
        self.assertEqual(A.job_state(job("a", cond="Complete")), "성공")

    def test_cluster_rows(self):
        items = [{"metadata": {"name": "eks-a", "labels": {"devoops/fenced": "true"}},
                  "status": {"conditions": [{"type": "Active", "status": "False"}]}},
                 {"metadata": {"name": "eks-b"}, "status": {"conditions": [{"type": "Active", "status": "True"}]}}]
        rows = {r["name"]: r for r in A.cluster_rows(items)}
        self.assertEqual(rows["eks-a"], {"name": "eks-a", "registered": True, "active": False, "fenced": True})
        self.assertTrue(rows["eks-b"]["active"])
        self.assertFalse(rows["eks-c"]["registered"])


class AppTest(unittest.TestCase):
    def test_blocks_second_run(self):
        kube = FakeKube([job("eks-on-20261210-000000-abcd", active=1)])
        with self.assertRaisesRegex(RuntimeError, "이미 실행 중"):
            A.App(kube, TEMPLATE).start({"action": "off"}, "x")
        self.assertEqual(kube.created, [])

    def test_starts_when_idle(self):
        kube = FakeKube([job("eks-off-20261209-000000-abcd", cond="Complete")])
        name = A.App(kube, TEMPLATE).start({"action": "on", "cluster_count": "1"}, "x")
        self.assertEqual(kube.created[0]["metadata"]["name"], name)


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.kube = FakeKube()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), A.make_handler(A.App(self.kube, TEMPLATE)))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def post(self, origin):
        req = urllib.request.Request(self.base + "/run", data=b"action=on&cluster_count=2&topology=spot", method="POST")
        if origin:
            req.add_header("Origin", origin)
        opener = urllib.request.build_opener(NoRedirect)
        try:
            return opener.open(req).status
        except urllib.error.HTTPError as e:
            return e.code

    def test_rejects_cross_origin(self):
        self.assertEqual(self.post("http://evil.example"), 403)
        self.assertEqual(self.post(None), 403)
        self.assertEqual(self.kube.created, [])

    def test_same_origin_creates_job_and_redirects(self):
        self.assertEqual(self.post(self.base), 303)
        self.assertEqual(len(self.kube.created), 1)

    def test_index_and_job_page_escape(self):
        self.assertIn("EKS 켜기", urllib.request.urlopen(self.base + "/").read().decode())
        self.post(self.base)
        name = self.kube.created[0]["metadata"]["name"]
        page = urllib.request.urlopen(f"{self.base}/jobs/{name}").read().decode()
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>x", page)

    def test_api_failure_returns_error_page(self):
        def boom(j): raise Exception("422 Unprocessable Entity")
        self.kube.create_job = boom
        req = urllib.request.Request(self.base + "/run", data=b"action=on&cluster_count=2&topology=spot", method="POST")
        req.add_header("Origin", self.base)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.build_opener(NoRedirect).open(req)
        self.assertEqual(cm.exception.code, 500)
        self.assertIn("Job을 만들지 못함", cm.exception.read().decode())

    def test_unknown_job_name_404(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(self.base + "/jobs/../../etc")
        self.assertEqual(cm.exception.code, 404)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


if __name__ == "__main__":
    unittest.main()
