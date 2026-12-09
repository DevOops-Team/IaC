"""GPU-395: DNS의 기본 zone upstream만 CAS로 변경한다. Pod DNS/노드 설정은 유지한다."""
import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import subprocess


def validate_upstreams(values, local_ip, cluster_dns):
    if not values or len(set(values)) != len(values):
        raise ValueError("upstream은 중복 없는 IP 목록이어야 합니다")
    for value in values:
        ip = ipaddress.ip_address(value)
        if (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast
                or value in (local_ip, cluster_dns)):
            raise ValueError("로컬/클러스터 DNS로 되돌아가는 upstream은 허용하지 않습니다")
    return values


def desired(corefile, upstreams, local_ip, nodelocal):
    lines = corefile.splitlines(keepends=True)
    depth = 0
    roots = []
    forward = []
    active = False
    for i, line in enumerate(lines):
        clean = line.split("#", 1)[0].strip()
        if depth == 0 and re.fullmatch(r"(?:\.|\.:53)\s*\{", clean):
            roots.append(i)
            active = True
        if active and depth == 1 and re.match(r"forward\s+\.\s+", clean):
            forward.append(i)
        depth += clean.count("{") - clean.count("}")
        if depth < 0:
            raise ValueError("Corefile 괄호 불일치")
        if active and depth == 0:
            active = False
    if depth or len(roots) != 1 or len(forward) != 1:
        raise ValueError("기본 zone/forward를 하나로 식별할 수 없습니다")
    root_start = roots[0]
    if not any(re.match(r"\s*loop\s*$", x) for x in lines[root_start:]):
        raise ValueError("loop 탐지는 유지해야 합니다")
    if not any(re.match(r"\s*reload\s*$", x) for x in lines[root_start:]):
        raise ValueError("reload 확인이 필요합니다")
    if nodelocal and not any(re.fullmatch(r"\s*bind\s+" + re.escape(local_ip) + r"\s*", x.rstrip()) for x in lines[root_start:]):
        raise ValueError("NodeLocal bind 주소 불일치")
    i = forward[0]
    match = re.fullmatch(r"(\s*)forward\s+\.\s+([^{}#]+?)(\s*\{)?\s*(#.*)?", lines[i].rstrip("\r\n"))
    if not match:
        raise ValueError("기본 forward 형식을 안전하게 변경할 수 없습니다")
    old = match[2].split()
    if old != ["/etc/resolv.conf"] and old != upstreams:
        raise ValueError("기존 upstream이 예상과 다릅니다. 별도 검토가 필요합니다")
    ending = "\n" if lines[i].endswith("\n") else ""
    lines[i] = match[1] + "forward . " + " ".join(upstreams) + (" {" if match[3] else "") + (" " + match[4] if match[4] else "") + ending
    return "".join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["plan", "apply", "rollback"])
    p.add_argument("--context", required=True)
    p.add_argument("--expected-api", required=True)
    p.add_argument("--upstream", nargs="+", required=True)
    p.add_argument("--local-ip", default="169.254.25.10")
    p.add_argument("--cluster-dns", default="10.233.0.3")
    p.add_argument("--backup-dir", required=True)
    a = p.parse_args()
    validate_upstreams(a.upstream, a.local_ip, a.cluster_dns)

    def k(args, body=None):
        r = subprocess.run(["kubectl", "--context", a.context, "--request-timeout=20s", *args],
                           input=json.dumps(body) if body is not None else None, capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("kubectl DNS 처리 실패: context·권한·동시 변경을 확인하세요")
        return r.stdout

    config = json.loads(k(["config", "view", "--minify", "-o", "json"]))
    if config["clusters"][0]["cluster"]["server"] != a.expected_api:
        raise ValueError("대상 API가 일치하지 않습니다")
    backup = Path(a.backup_dir)
    documents = []
    for name in ["coredns", "nodelocaldns"]:
        live = json.loads(k(["-n", "kube-system", "get", "configmap", name, "-o", "json"]))
        before = live["data"]["Corefile"]
        if "Corefile-second" in live["data"]:
            raise ValueError("secondary Corefile은 이번 도구의 대상이 아닙니다")
        if a.mode == "rollback":
            record = json.loads((backup / (name + ".json")).read_text())
            if before != record["after"]:
                raise ValueError("적용 후 다른 변경이 있어 rollback을 중단합니다")
            after = record["before"]
        else:
            after = desired(before, a.upstream, a.local_ip, name == "nodelocaldns")
        documents.append((name, live, before, after))
    if a.mode == "apply" and any((backup / (n + ".json")).exists() for n, *_ in documents):
        raise ValueError("백업 경로가 이미 사용 중입니다. 새 경로를 지정하세요")
    # 두 대상을 검증한 뒤 쓴다. ConfigMap별 CAS로 동시 변경을 거부한다.
    for name, live, before, after in documents:
        if a.mode == "apply":
            backup.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = backup / (name + ".json")
            with path.open("x", encoding="utf-8") as f:
                json.dump({"before": before, "after": after, "resourceVersion": live["metadata"]["resourceVersion"]}, f)
            path.chmod(0o600)
        if a.mode != "plan" and before != after:
            patch = [{"op": "test", "path": "/metadata/resourceVersion", "value": live["metadata"]["resourceVersion"]},
                     {"op": "test", "path": "/data/Corefile", "value": before},
                     {"op": "replace", "path": "/data/Corefile", "value": after}]
            k(["-n", "kube-system", "patch", "configmap", name, "--type=json", "--patch", json.dumps(patch)])
        print(json.dumps({"configmap": name, "mode": a.mode, "changed": before != after,
                          "before_sha256": hashlib.sha256(before.encode()).hexdigest(),
                          "after_sha256": hashlib.sha256(after.encode()).hexdigest()}))


if __name__ == "__main__":
    main()
