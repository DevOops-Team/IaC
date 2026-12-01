"""펜싱이 끝난 EKS의 Argo 재생성을 멈추고 Kueue visibility APIService만 정리한다."""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

API_SERVICE = 'v1beta2.visibility.kueue.x-k8s.io'
WORKER_LABEL = 'devoops.site/gpu-worker'
PROXY_KEYS = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')


class Preparation:
    def __init__(self, args):
        self.args = args
        self.direct = {k: v for k, v in os.environ.items() if k not in PROXY_KEYS}

    def command(self, cmd, direct=False, missing_cluster=False):
        result = subprocess.run(cmd, env=self.direct if direct else None,
                                capture_output=True, text=True, timeout=60)
        if result.returncode:
            if missing_cluster and re.search(
                    r'\(ResourceNotFoundException\) when calling the DescribeCluster operation', result.stderr):
                return None
            # AWS/kubectl 응답에는 인증 설정이 포함될 수 있어 원문을 출력하지 않는다.
            raise RuntimeError(f'{cmd[0]} {cmd[1]} 실패: 접속·인증·권한을 확인하세요. destroy는 시작하지 않습니다.')
        return result.stdout

    def aws(self, *args, missing_cluster=False):
        return self.command(['aws', '--profile', self.args.profile, '--region', self.args.region,
                             *args], direct=True, missing_cluster=missing_cluster)

    def kubectl(self, config, *args, direct=False):
        return self.command(['kubectl', '--kubeconfig', str(config), '--request-timeout=15s', *args], direct=direct)

    def get(self, config, kind, name, namespace=None, direct=False):
        args = ['get', kind, name, '--ignore-not-found', '-o', 'json']
        if namespace:
            args += ['-n', namespace]
        raw = self.kubectl(config, *args, direct=direct)
        return json.loads(raw) if raw.strip() else None

    def argo_preflight(self, alias, endpoint):
        manager = self.args.manager_kubeconfig
        name = 'cluster-' + alias
        secret = self.get(manager, 'secret', name, 'argocd')
        if secret:
            data = secret.get('data', {})
            if (secret['metadata'].get('labels', {}).get('argocd.argoproj.io/secret-type') != 'cluster'
                    or base64.b64decode(data.get('name', '')).decode() != alias
                    or base64.b64decode(data.get('server', '')).decode() != endpoint):
                raise RuntimeError(f'{name}: Argo 클러스터 신원 불일치')
        apps = []
        for component in ('scheduling', 'monitoring'):
            app_name = f'gpu-eks-{component}-{alias}'
            app = self.get(manager, 'application.argoproj.io', app_name, 'argocd')
            if app:
                owner = f'gpu-eks-{component}'
                if (app.get('spec', {}).get('destination', {}).get('name') != alias
                        or app['metadata'].get('finalizers')
                        or not any(x.get('kind') == 'ApplicationSet' and x.get('name') == owner
                                   for x in app['metadata'].get('ownerReferences', []))):
                    raise RuntimeError(f'{app_name}: 소유자·목적지·삭제 finalizer 확인 필요')
                appset = self.get(manager, 'applicationset.argoproj.io', owner, 'argocd')
                if not appset or appset.get('spec', {}).get('syncPolicy', {}).get('preserveResourcesOnDeletion') is not True:
                    raise RuntimeError(f'{owner}: 원격 리소스 보존 설정 필요')
            apps.append(app_name)
        return secret, apps

    def unregister(self, alias, secret, apps):
        manager = self.args.manager_kubeconfig
        if secret and secret['metadata'].get('labels', {}).get(WORKER_LABEL) == 'true':
            self.kubectl(manager, '-n', 'argocd', 'label', 'secret', 'cluster-' + alias,
                         WORKER_LABEL + '-', '--resource-version=' + secret['metadata']['resourceVersion'])
        deadline = time.monotonic() + self.args.argo_timeout
        while any(self.get(manager, 'application.argoproj.io', name, 'argocd') for name in apps):
            if time.monotonic() >= deadline:
                raise RuntimeError(f'{alias}: Argo Application 정리 대기 초과. 등록 라벨은 내려간 상태입니다.')
            time.sleep(2)

    def prepare(self, outputs):
        entry = outputs.get('cluster_names')
        if entry is None and not outputs:
            print('EKS output 없음: 이미 삭제됐거나 배포 전입니다.')
            return
        if not isinstance(entry, dict) or not isinstance(entry.get('value'), dict):
            raise RuntimeError('Terraform cluster_names output 형식 오류')
        names = entry['value']
        with tempfile.TemporaryDirectory(prefix='devoops-eks-destroy-') as temp:
            targets = []
            # 모든 대상의 신원·접근·소유자를 먼저 검증한다. 한 대상이 실패하면 다른 대상도 변경하지 않는다.
            for key, name in sorted(names.items()):
                if not re.fullmatch(r'[a-z0-9-]+', key) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', name):
                    raise RuntimeError('잘못된 클러스터 식별자')
                raw = self.aws('eks', 'describe-cluster', '--name', name, '--output', 'json', missing_cluster=True)
                if raw is None:
                    print(f'{name}: AWS에 이미 없음, 건너뜀')
                    continue
                cluster = json.loads(raw)['cluster']
                arn = cluster['arn'].split(':')
                if (len(arn) != 6 or arn[2:5] != ['eks', self.args.region, self.args.account]
                        or arn[5] != 'cluster/' + name or cluster['name'] != name):
                    raise RuntimeError(f'{name}: 계정·리전·이름 불일치')
                config = Path(temp) / (key + '.kubeconfig')
                args = ['eks', 'update-kubeconfig', '--name', name, '--kubeconfig', str(config), '--alias', name]
                proxy = os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy')
                if proxy:
                    # kubectl 전송만 프록시를 사용하고 aws get-token은 직접 AWS에 접속한다.
                    args += ['--proxy-url', proxy]
                self.aws(*args)
                api = self.get(config, 'apiservice', API_SERVICE, direct=True)
                if api:
                    spec = api.get('spec', {})
                    if (spec.get('group') != 'visibility.kueue.x-k8s.io' or spec.get('version') != 'v1beta2'
                            or spec.get('service', {}).get('namespace') != 'kueue-system'
                            or spec.get('service', {}).get('name') != 'kueue-visibility-server'):
                        raise RuntimeError(f'{name}: visibility APIService 대상이 예상과 다릅니다.')
                alias = 'eks-' + key
                secret, apps = self.argo_preflight(alias, cluster['endpoint'])
                targets.append((name, alias, config, secret, apps, bool(api)))
            for name, alias, config, secret, apps, exists in targets:
                self.unregister(alias, secret, apps)
                if exists:
                    self.kubectl(config, 'delete', 'apiservice', API_SERVICE, '--ignore-not-found',
                                 '--wait=true', '--timeout=30s', direct=True)
                print(f'{name}: Argo 재생성 중지·visibility 정리 완료 (기존 APIService={exists})')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('profile', 'region', 'account', 'manager-kubeconfig'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--argo-timeout', type=int, default=90)
    args = parser.parse_args()
    os.umask(0o077)
    Preparation(args).prepare(json.load(sys.stdin))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print(f'EKS 삭제 준비 실패: {error}', file=sys.stderr)
        sys.exit(1)
