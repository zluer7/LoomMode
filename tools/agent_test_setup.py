"""Prepare a pinned Objective or legacy one-Task setup without starting a Host.

Original Owner Stage/resource/supplement files are supplied independently.
This tool never writes Owner authorization, relay attestation or business files.
"""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from loommode.host.bootstrap import CallerVerification, _binary, _pinned, _regular, _directory, _output_path, inspect_config
from loommode.workflow.errors import WorkflowError
from loommode.workflow.state import unique_json_object


def pin(path):
    original = _regular(Path(path))  # Inspect original spelling before resolve.
    return {'path': str(original.resolve(strict=True)),
            'sha256': hashlib.sha256(original.read_bytes()).hexdigest()}


def put(path, value):
    raw = value if isinstance(value, str) else json.dumps(value, indent=2)
    with Path(path).open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(raw + '\n')
    return pin(path)


def prepare_finite(request, target, *, activate, owner_source_sha256):
    config_pin, owner = request['bootstrap'], request['owner_source']
    _pinned(owner)
    facts = inspect_config(config_pin['path'], expected_sha256=config_pin['sha256'])
    config = facts['value']
    if (config['schema_version'] != 3 or 'continuation' not in config
            or owner not in config['authorities'].values()):
        raise WorkflowError('finite setup requires a current pinned delegation and original Owner source')
    if activate and (owner_source_sha256 != owner['sha256'] or not config['grants']['allow_progress']):
        raise WorkflowError('explicit current Owner-source pin and progress grant required')
    from loommode.host.bootstrap import preflight
    preflight(config_pin['path'], expected_sha256=config_pin['sha256'])
    target = Path(target).absolute()
    _output_path(target.parent, target)
    if target.is_relative_to(ROOT) or any(root.is_relative_to(target) or target.is_relative_to(root)
                                         for root in facts['roots'].values()):
        raise WorkflowError('management inputs must be disjoint from project and runtime stores')
    target.mkdir()
    factory = put(target/'factory.py', f'''from loommode.host.bootstrap import create_host as assemble
from loommode.workflow.errors import WorkflowError
CANONICAL_FACTORY_API = 1
CONFIG = {config_pin!r}
def create_host(*, canonical_context):
    if not {bool(activate)!r}:
        raise WorkflowError("inert finite setup cannot start a Host")
    return assemble(CONFIG["path"], expected_sha256=CONFIG["sha256"], canonical_context=canonical_context)
''')
    ref = config['stage_authorization_ref']
    binding = {'schema_version': 1, 'project': config['project'], 'stage_id': config['stage_id'],
               'workspace': str(facts['roots']['workspace']), 'stage_authorization_ref': ref,
               'stage_authorization_sha256': hashlib.sha256(facts['authorities'][ref].encode()).hexdigest(),
               'decision_role': 'Decision', 'grants': config['grants'],
               'runtime': {'kind': 'development', 'source_root': str(ROOT / 'src'),
                           'approval_ref': 'owner-original'}, 'factory': factory}
    binding_pin = put(target/'canonical-binding.json', binding)
    result = {'origin': 'FINITE_SETUP_CONFIGURATION_ONLY', 'active': bool(activate), 'authority_authenticated': False,
              'binding': binding_pin, 'model_calls': 0}
    put(target/'SETUP.json', result)
    return result


def prepare_objective(request, target, *, activate, owner_source_sha256):
    from loommode.tools.project_test import ProjectTestSandbox
    from loommode.workflow.governance import ScopeGrant, stage_tuple

    required = {'kind', 'opening_stage', 'owner_source', 'resource_authorization',
                'codex_binary', 'test_python', 'readable_paths'}
    if set(request) != required:
        raise WorkflowError('explicit public Objective setup request required')
    owner = request['owner_source']
    _, owner_raw = _pinned(owner)
    grant = ScopeGrant.from_authority('objective', owner_raw.decode('utf-8-sig'))
    stage = request['opening_stage']
    if grant.scope != 'OBJECTIVE' or not grant.covers_stage(stage):
        raise WorkflowError('opening Stage must be covered by the original Objective')
    if activate and owner_source_sha256 != owner['sha256']:
        raise WorkflowError('activation requires the exact original Owner-source hash')
    _, resource_raw = _pinned(request['resource_authorization'])
    resource = json.loads(resource_raw, object_pairs_hook=unique_json_object)
    roots = {'workspace': _directory(grant.workspace)}
    roots.update({key: _directory(resource[key]) for key in ('records_root', 'runtime_root')})
    target = Path(target).absolute()
    _output_path(target.parent, target)
    if (target == ROOT or target.is_relative_to(ROOT) or ROOT.is_relative_to(target)
            or any(root.is_relative_to(target) or target.is_relative_to(root) for root in roots.values())):
        raise WorkflowError('management inputs must be disjoint from installation, project and runtime stores')
    policy = pin(ROOT / 'config/policy/Objective_2.1.0.md')
    python = _binary(request['test_python'], name='Python')
    codex = _binary(request['codex_binary'])
    launcher = ProjectTestSandbox(codex, roots['runtime_root'] / 'project-tests',
                                  python.resolve(strict=True), request['test_python']['sha256'])
    config = {
        'schema_version': 3, 'project': grant.project, 'stage_id': stage,
        **{key: str(root) for key, root in roots.items()}, 'records_tuple': list(stage_tuple(stage)),
        'stage_authorization_ref': 'objective',
        **dict.fromkeys(('governance_policy_ref', 'soft_window_policy_ref', 'objective_policy_ref',
                         'development_policy_ref', 'collaboration_policy_ref'), 'public-objective-policy'),
        'authorities': {'objective': owner, 'resources': request['resource_authorization'],
                        'public-objective-policy': policy},
        'roles': {role: pin(ROOT / 'config/roles' / (role + '.md'))
                  for role in ('Promoter', 'Constraint', 'Discussant', 'Decision')},
        'codex': {'binary': request['codex_binary'], 'supported_versions': ['0.160.1'],
                  'connect_on_assembly': bool(activate), 'executor_mode': 'host_bounded'},
        'project_test_python': request['test_python'],
        'policy': {'readable': request['readable_paths'], 'writable': [],
                   'tests': [{'test_id': 'unit', 'argv': list(launcher.discovery),
                              'cwd': '.', 'timeout_seconds': 120}]},
        'task_policies': {},
        'grants': {'allow_progress': bool(activate), 'allow_owner_events': bool(activate),
                   'local_commit_authorized': resource.get('local_commit_authorized') is True},
        'continuation': {'grant_ref': 'objective', 'resource_ref': 'resources', 'successors': []},
    }
    target.mkdir()
    config_pin = put(target / 'bootstrap.json', config)
    return prepare_finite({'bootstrap': config_pin, 'owner_source': owner}, target / 'canonical',
                          activate=activate, owner_source_sha256=owner_source_sha256)


def prepare(request_path, target, *, activate=False, owner_source_sha256=None):
    request_pin = pin(request_path)
    request = json.loads(_pinned(request_pin)[1], object_pairs_hook=unique_json_object)
    if isinstance(request, dict) and request.get('kind') == 'LOOMMODE_2_1_OBJECTIVE_SETUP':
        return prepare_objective(request, target, activate=activate, owner_source_sha256=owner_source_sha256)
    if isinstance(request, dict) and set(request) == {'bootstrap', 'owner_source'}:
        return prepare_finite(request, target, activate=activate, owner_source_sha256=owner_source_sha256)
    fields = {'project','stage_id','task_id','caller_id','workspace','records_root','runtime_root',
              'records_tuple','owner_source','stage_authority','resource_authorization','resource_supplement',
              'codex','policy'}
    if not isinstance(request, dict) or set(request) != fields:
        raise WorkflowError('explicit one-Task setup request schema required')
    originals = {key: _pinned(request[key])[1] for key in
                 ('owner_source','stage_authority','resource_authorization','resource_supplement')}
    if any(not body.strip() for body in originals.values()):
        raise WorkflowError('nonempty independently supplied original authority required')
    if activate and owner_source_sha256 != request['owner_source']['sha256']:
        raise WorkflowError('explicit current Owner-source pin required for activation')
    resource = json.loads(originals['resource_authorization'], object_pairs_hook=unique_json_object)
    identity = {k: request[k] for k in ('project','stage_id','task_id','workspace','caller_id')}
    if any(resource.get(k) != v for k,v in identity.items()):
        raise WorkflowError('actual Owner resource identity differs from requested setup')
    # Source originals refer to these fixed local names, never to mutable spend.
    expected = {'owner_source_ref':'owner-original','supplement_ref':'resource-supplement',
                'preparation_ref':'prepared-inputs'}
    if any(resource.get(k) != v for k,v in expected.items()):
        raise WorkflowError('resource original must select exact distinct immutable sources')
    limits = resource['limits']
    CallerVerification.validate_limits(limits)
    for key in ('workspace','records_root','runtime_root'):
        _directory(request[key])
    target = Path(target).absolute()
    _output_path(target.parent, target)
    if target.exists() or target.is_relative_to(ROOT):
        raise WorkflowError('new external management input directory required')
    for key in ('workspace','records_root','runtime_root'):
        root = Path(request[key])
        if target.is_relative_to(root) or root.is_relative_to(target):
            raise WorkflowError('management inputs must be disjoint from live stores/workspace')
    target.mkdir(parents=True)
    scope = copy.deepcopy(request['policy']['writable'])
    prep = {'origin':'CALLER_PREPARATION_MANIFEST', **identity, 'scope':scope,
            'pins':{'setup-request':request_pin,'caller-helper':pin(ROOT/'tools/agent_test_caller.py'),
                    'setup-helper':pin(Path(__file__))}}
    authorities = {'owner-original':request['owner_source'],'owner-stage':request['stage_authority'],
                   'approved-resources':request['resource_authorization'],
                   'resource-supplement':request['resource_supplement'],
                   'prepared-inputs':put(target/'prepared-inputs.json', prep)}
    caller = {'origin':'CALLER_VERIFICATION_INPUT', **identity,
              'resource_ref':'approved-resources', 'approved_limits':limits, 'scope':scope, **expected}
    authorities['caller-input'] = put(target/'caller-input.json', caller)
    config = {'schema_version':1, **{k:request[k] for k in ('project','stage_id','workspace','records_root','runtime_root','records_tuple')},
              'stage_authorization_ref':'owner-stage', 'authorities':authorities,
              'roles':{role:pin(ROOT/'config/roles'/(role+'.md')) for role in ('Promoter','Constraint','Discussant','Decision')},
              'codex':{**request['codex'],'connect_on_assembly':bool(activate)},
              'policy':{k: v for k, v in request['policy'].items() if k != 'required_test_ids'},
              'task_policies':{request['task_id']:request['policy']},
              'grants':{'allow_progress':bool(activate),'allow_owner_events':bool(activate),'local_commit_authorized':False},
              'caller_verification_ref':'caller-input'}
    config_pin = put(target/'bootstrap.json', config)
    # Full original validation before the factory is ever imported. A failed
    # generation is left as evidence and cannot overwrite or activate old output.
    inspect_config(config_pin['path'], expected_sha256=config_pin['sha256'])
    helper_pin = pin(ROOT/'tools/agent_test_caller.py')
    factory = '''"""Generated reviewed first-use factory; not an authorization source."""
import hashlib
import importlib.util
import json
from pathlib import Path
from loommode.host.bootstrap import create_host as assemble
CANONICAL_FACTORY_API = 1
CONFIG = %r
REQUEST = %r
CALLER = %r
ACTIVE = %r
def create_host(*, canonical_context):
    supervisor = assemble(CONFIG['path'], expected_sha256=CONFIG['sha256'], canonical_context=canonical_context)
    if ACTIVE:
        if hashlib.sha256(Path(CALLER['path']).read_bytes()).hexdigest() != CALLER['sha256']:
            raise ValueError('caller helper source drift')
        spec = importlib.util.spec_from_file_location('loommode_one_task_caller', CALLER['path'])
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        config = json.loads(Path(CONFIG['path']).read_text(encoding='utf-8'))
        supervisor._agent_test_caller = module.install(supervisor, config=config, request_pin=REQUEST)
    return supervisor
''' % (config_pin, request_pin, helper_pin, bool(activate))
    factory_pin = put(target/'factory.py', factory)
    normalized_authority = originals['stage_authority'].decode('utf-8-sig')
    binding = {'schema_version':1,'project':request['project'],'stage_id':request['stage_id'],
               'workspace':request['workspace'],'stage_authorization_ref':'owner-stage',
               'stage_authorization_sha256':hashlib.sha256(normalized_authority.encode()).hexdigest(),
               'decision_role':'Decision','grants':config['grants'],
               'runtime':{'kind':'development','source_root':str(ROOT/'src'),
                          'approval_ref':'owner-original'},'factory':factory_pin}
    put(target/'canonical-binding.json', binding)
    result={'origin':'ONE_TASK_SETUP_CONFIGURATION_ONLY','active':bool(activate),
            'authority_authenticated':False,'request_pin':request_pin,'config':config_pin,
            'factory':factory_pin,'new_inputs':str(target),'model_calls':0,
            'limits':'Pins and activation flags do not authenticate or create Owner permission. Actual later Owner authorization is required. No relay attestation/accounting/State/model launch was generated.'}
    put(target/'SETUP.json', result)
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request',type=Path,required=True)
    parser.add_argument('--target',type=Path,required=True)
    parser.add_argument('--activate',action='store_true',help='Only after actual later Owner authorization; never for offline installation')
    parser.add_argument('--owner-source-sha256')
    args=parser.parse_args(argv)
    print(json.dumps(prepare(args.request,args.target,activate=args.activate,
                             owner_source_sha256=args.owner_source_sha256),indent=2))


if __name__=='__main__':
    main()
