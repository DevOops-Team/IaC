"""run.sh를 실제 실행하되 AWS·kubectl·Terraform만 대체하여 삭제 순서와 실패 경계를 검증한다."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[3]
STUB = r'''#!/usr/bin/env python3
import base64,json,os,sys
from pathlib import Path
name=Path(sys.argv[0]).name;args=sys.argv[1:];root=Path(os.environ['FIXTURE'])
with (root/'calls.jsonl').open('a') as f:f.write(json.dumps({'tool':name,'args':args,'proxy':os.getenv('HTTPS_PROXY')})+'\n')
def value(flag):return args[args.index(flag)+1]
def emit(obj):print(json.dumps(obj))
scenario=os.getenv('SCENARIO','')
if name=='terraform':
 if 'show' in args:
  bootstrap='bootstrap.tfplan' in args[-1]
  existing=scenario=='existing_gpu' or (root/'bootstrap-done').exists()
  n=0 if bootstrap else 4
  after={'cluster_name':'devoops-prod-eks-a','node_group_name':'devoops-prod-eks-a-gpu-training',
         'scaling_config':[{'min_size':n,'desired_size':n,'max_size':4}],
         'subnet_ids':['subnet-a'],'instance_types':['g4dn.xlarge'],'capacity_type':'SPOT'}
  before=dict(after,scaling_config=[{'min_size':0,'desired_size':0,'max_size':4}]) if existing else None
  emit({'resource_changes':[{'address':'module.eks["a"].aws_eks_node_group.gpu["training"]',
        'change':{'actions':['update'] if existing else ['create'],'before':before,'after':after}}]})
 if 'apply' in args and 'bootstrap.tfplan' in args[-1]:(root/'bootstrap-done').touch()
 if 'output' in args:
  names={'a':'devoops-prod-eks-a','b':'devoops-prod-eks-b'}
  emit(names if 'cluster_names' in args else ({'cluster_names':{'value':names}} if scenario!='empty' else {}))
elif name=='aws':
 if 'get-caller-identity' in args:print('123456789012' if value('--query')=='Account' else 'arn:aws:iam::123456789012:role/operator')
 elif 'list-roles' in args:emit({'Roles':[{'RoleName':'AWSReservedSSO_'+n+'_abcdef','Arn':'arn:aws:iam::123456789012:role/'+n} for n in ['DevOopsMonitoringOperator','DevOopsGpuFaultOperator']]})
 elif 'list-access-entries' in args:emit({'accessEntries':[]})
 elif 'describe-cluster' in args:
  cluster=value('--name')
  if scenario in ('missing','denied') and cluster.endswith('-a'):
   code='ResourceNotFoundException' if scenario=='missing' else 'AccessDeniedException'
   print('An error occurred ('+code+') when calling the DescribeCluster operation',file=sys.stderr);sys.exit(1)
  emit({'cluster':{'name':cluster,'arn':'arn:aws:eks:us-east-2:'+('999999999999' if scenario=='account' else '123456789012')+':cluster/'+cluster,'endpoint':'https://'+cluster+'.example'}})
 elif 'update-kubeconfig' in args:Path(value('--kubeconfig')).write_text('temporary credential configuration')
 elif 'describe-nodegroup' in args:
  emit({'nodegroup':{'status':'ACTIVE','nodegroupArn':'arn:aws:eks:us-east-2:123456789012:nodegroup/devoops-prod-eks-a/devoops-prod-eks-a-gpu-training/id'}})
elif name=='kubectl':
 if 'current-context' in args:print('manager')
 elif 'get' in args:
  index=args.index('get');kind,obj=args[index+1:index+3]
  if kind=='apiservice':
   if scenario=='unreachable' and Path(value('--kubeconfig')).name.startswith('b.'):
    print('timeout',file=sys.stderr);sys.exit(1)
   if scenario!='absent':emit({'spec':{'group':'visibility.kueue.x-k8s.io','version':'v1beta2','service':{'namespace':'kueue-system','name':'foreign' if scenario=='foreign' else 'kueue-visibility-server'}}})
  elif kind=='secret':
   alias=obj.removeprefix('cluster-');cluster='devoops-prod-'+alias
   emit({'metadata':{'resourceVersion':'1','labels':{'argocd.argoproj.io/secret-type':'cluster','devoops.site/gpu-worker':'true'}},'data':{'name':base64.b64encode(alias.encode()).decode(),'server':base64.b64encode(('https://'+cluster+'.example').encode()).decode()}})
  elif kind=='application.argoproj.io':
   alias='eks-'+obj.rsplit('-',1)[1];component='monitoring' if '-monitoring-' in obj else 'scheduling'
   if not (root/('removed-'+alias)).exists():emit({'metadata':{'ownerReferences':[{'kind':'ApplicationSet','name':'gpu-eks-'+component}],'finalizers':['resources-finalizer.argocd.argoproj.io'] if scenario=='finalizer' else []},'spec':{'destination':{'name':alias}}})
  elif kind=='applicationset.argoproj.io':emit({'spec':{'syncPolicy':{'preserveResourcesOnDeletion':scenario!='prune'}}})
 elif 'label' in args:(root/('removed-'+args[args.index('secret')+1].removeprefix('cluster-'))).touch()
 elif 'delete' in args:
  alias='eks-'+Path(value('--kubeconfig')).name[0]
  if not (root/('removed-'+alias)).exists():sys.exit('Argo would recreate the APIService')
'''


@unittest.skipIf(os.name == 'nt', 'Bash 프로세스 경계 검증은 Linux/WSL에서 실행')
class DestroyPreparationTests(unittest.TestCase):
    def run_case(self, scenario='', command='destroy', extra=()):
        with tempfile.TemporaryDirectory(prefix='eks destroy test ') as temp:
            root = Path(temp)
            repo = root/'repo'
            (repo/'terraform/config').mkdir(parents=True)
            for part in ('state', 'live/base', 'live/eks'):
                (repo/'terraform'/part).mkdir(parents=True)
            (repo/'scripts/eks').mkdir(parents=True)
            (repo/'terraform/run.sh').write_text((REPO/'terraform/run.sh').read_text())
            shutil.copyfile(REPO/'scripts/eks/prepare_destroy.py', repo/'scripts/eks/prepare_destroy.py')
            shutil.copyfile(REPO/'scripts/eks/apply_gpu_staged.py', repo/'scripts/eks/apply_gpu_staged.py')
            shutil.copyfile(REPO/'scripts/eks/adopt_operator_access.py', repo/'scripts/eks/adopt_operator_access.py')
            # Mock the network sync boundary here; real CAS/VSO behavior has separate tests.
            (repo/'scripts/eks/sync_vault_credentials.py').write_text(
                'import json,os\nfrom pathlib import Path\n'
                'def record(name):\n'
                ' with (Path(os.environ["FIXTURE"])/"calls.jsonl").open("a") as f: f.write(json.dumps({"tool": name, "args": []})+"\\n")\n'
                'class Vault:\n def request(self,*args): record("vault-preflight")\n'
                'class Sync:\n def __init__(self,*args): pass\n def run(self,*args): record("vault-sync")\n')
            (repo/'terraform/config/prod.yaml').write_text('project: devoops\nenvironment: prod\nregion: us-east-2\n')
            (root/'manager').touch()
            (root/'k8s/scheduling/ops').mkdir(parents=True)
            (root/'k8s/scheduling/ops/eks_gate.py').write_text(
                '# mark_eks_off\nimport json,os,sys\nfrom pathlib import Path\n'
                'with (Path(os.environ["FIXTURE"])/"calls.jsonl").open("a") as f:'
                'f.write(json.dumps({"tool":"fence","args":sys.argv[1:]})+"\\n")\n'
                'sys.exit(1 if os.getenv("SCENARIO")=="fence" else 0)\n')
            (root/'modules').mkdir();(root/'modules/kubernetes.py').touch()
            (root/'bin').mkdir()
            for name in ('aws', 'terraform', 'kubectl'):
                path = root/'bin'/name;path.write_text(STUB);path.chmod(0o755)
            env = os.environ.copy()
            env.update(PATH=str(root/'bin')+os.pathsep+env['PATH'], FIXTURE=str(root), SCENARIO=scenario,
                       ONPREM_KUBECONFIG=str(root/'manager'), K8S_REPO=str(root/'k8s'),
                       TF_PLUGIN_CACHE_DIR=str(root/'cache'), PYTHON=shutil.which('python3'),
                       PYTHONPATH=str(root/'modules'), HTTPS_PROXY='socks5://127.0.0.1:1080')
            result = subprocess.run(['bash', str(repo/'terraform/run.sh'), command, 'eks', '-y', *extra],
                                    env=env, capture_output=True, text=True, timeout=30)
            calls = [json.loads(line) for line in (root/'calls.jsonl').read_text().splitlines()]
            return result, calls

    def destroys(self, calls):
        return [i for i, x in enumerate(calls) if x['tool']=='terraform' and 'destroy' in x['args']]

    def test_fence_unregister_cleanup_then_destroy_with_proxy_separation(self):
        result, calls = self.run_case()
        self.assertEqual(result.returncode, 0, result.stderr)
        fence = [i for i,x in enumerate(calls) if x['tool']=='fence']
        labels = [i for i,x in enumerate(calls) if x['tool']=='kubectl' and 'label' in x['args']]
        deletes = [i for i,x in enumerate(calls) if x['tool']=='kubectl' and 'delete' in x['args']]
        self.assertEqual(len(fence), 2);self.assertEqual(len(deletes), 2)
        self.assertLess(max(fence), min(labels));self.assertLess(max(deletes), self.destroys(calls)[0])
        for index in deletes:
            self.assertLess(min(labels), index)
            self.assertIn('v1beta2.visibility.kueue.x-k8s.io', calls[index]['args'])
            self.assertIsNone(calls[index]['proxy'])
        updates=[x for x in calls if x['tool']=='aws' and 'update-kubeconfig' in x['args']]
        self.assertTrue(all('--proxy-url' in x['args'] and x['proxy'] is None for x in updates))

    def test_missing_api_or_cluster_and_empty_state_are_idempotent(self):
        for scenario in ('absent', 'missing', 'empty'):
            with self.subTest(scenario=scenario):
                result,calls=self.run_case(scenario)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertEqual(len(self.destroys(calls)),1)

    def test_failure_never_reaches_destroy_or_partial_mutation(self):
        for scenario in ('fence','denied','account','unreachable','foreign','finalizer','prune'):
            with self.subTest(scenario=scenario):
                result,calls=self.run_case(scenario)
                self.assertNotEqual(result.returncode,0)
                self.assertFalse(self.destroys(calls))
                self.assertFalse([x for x in calls if x['tool']=='kubectl' and any(a in x['args'] for a in ('label','delete'))])

    def test_skip_fence_still_cleans_visibility(self):
        result,calls=self.run_case(extra=('--skip-fence',))
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse([x for x in calls if x['tool']=='fence'])
        self.assertEqual(len([x for x in calls if x['tool']=='kubectl' and 'delete' in x['args']]),2)

    def test_plan_does_not_unregister_or_delete(self):
        result,calls=self.run_case(command='plan')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse([x for x in calls if x['tool']=='kubectl'])

    def test_default_apply_prepares_zero_and_never_automatically_scales(self):
        result, calls = self.run_case(command='apply', extra=('--topology', 'spot'))
        self.assertEqual(result.returncode, 0, result.stderr)
        plans = [x for x in calls if x['tool']=='terraform' and 'plan' in x['args']]
        applies = [x for x in calls if x['tool']=='terraform' and 'apply' in x['args']]
        self.assertEqual(len(applies), 1)
        self.assertIn('bootstrap.tfplan', applies[0]['args'][-1])
        self.assertEqual(len([x for x in calls if x['tool']=='vault-sync']), 1)
        self.assertTrue(all('-var=deployment_profile=spot' in x['args'] for x in plans))
        self.assertIsNone(next(x for x in calls if x['tool']=='aws' and 'describe-nodegroup' in x['args'])['proxy'])


if __name__ == '__main__':
    unittest.main()
