"""Small explicit first-use Codex-only assembly; no installation or migration.

The reviewed factory pins this configuration. Static inspection never imports a
factory, opens old State, reads credentials, runs Codex or creates directories.
"""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import stat
from dataclasses import replace

from loommode.workflow.errors import WorkflowError
from loommode.workflow.state import identity, unique_json_object
from loommode.tools.filesystem import normalize_relative


def _regular(path):
    from .materials import LocalMaterials
    path = Path(path)
    if not path.is_absolute():
        raise WorkflowError('bootstrap paths must be absolute')
    if (any(part.casefold() in {'.git', '.ssh', '.aws'} for part in path.parts)
            or path.name.casefold() in {'state.json', 'contexts.json', 'auth.json', 'credentials', 'credentials.json'}
            or path.suffix.casefold() in {'.key', '.pem', '.pfx'}):
        raise WorkflowError('credential, saved State or protected Git input refused')
    LocalMaterials._regular(path)
    return path


def _pinned(reference):
    if not isinstance(reference, dict) or set(reference) != {'path', 'sha256'}:
        raise WorkflowError('explicit file and raw-byte SHA256 required')
    path = _regular(reference['path'])
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != reference['sha256']:
        raise WorkflowError('bootstrap input bytes changed')
    return path, raw


def _directory(value):
    from .materials import LocalMaterials
    path = Path(value)
    if not path.is_absolute():
        raise WorkflowError('absolute approved directory required')
    if any(part.casefold() in {'.git', '.ssh', '.aws'} for part in path.parts):
        raise WorkflowError('protected directory is not a first-use store')
    LocalMaterials._regular(path, directory=True)
    return path.resolve(strict=True)


def _output_path(root, path):
    """First-use stores only: check existing components before following any.

    Rechecked at actual store operations; this does not promise atomic defense
    against an adversary concurrently replacing directories during a write.
    """
    root, path = Path(root), Path(path)
    if not root.is_absolute() or not path.is_absolute() or '..' in path.parts or not path.is_relative_to(root):
        raise WorkflowError('bootstrap output escapes its approved root')
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break  # The remaining suffix does not exist; do not create it here.
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise WorkflowError('bootstrap linked output namespace refused')
        if current != path and not stat.S_ISDIR(info.st_mode):
            raise WorkflowError('bootstrap output ancestor is not a directory')
        if current == path and stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise WorkflowError('bootstrap hardlinked output file refused')
    if not path.resolve(strict=False).is_relative_to(root):
        raise WorkflowError('bootstrap output escapes its approved root')
    return path


def _state_store(root, project, stage):
    from loommode.workflow.state import StateStore
    _output_path(root, root / 'workflow' / project / stage / 'state.json')
    class FirstUseStateStore(StateStore):
        _written = False

        def save(self, state):
            _output_path(root, self.path)
            if not self._written and self.path.exists():
                raise WorkflowError('first-use State appeared before initial write')
            super().save(state)
            self._written = True
    return FirstUseStateStore(root, project, stage)


def _registry(root, path):
    from loommode.codex.context import ContextRegistry
    _output_path(root, path)
    _output_path(root, path.with_suffix(path.suffix + '.tmp'))
    if path.exists() or path.with_suffix(path.suffix + '.tmp').exists():
        raise WorkflowError('first-use Registry appeared before assembly')
    class FirstUseRegistry(ContextRegistry):
        def _save(self):
            _output_path(root, self.persistence_path)
            _output_path(root, self.persistence_path.with_suffix(self.persistence_path.suffix + '.tmp'))
            super()._save()
    return FirstUseRegistry(path)


def _empty_records_tuple(root, parts):
    for bucket in ('Process/Constraints', 'Process/Working', 'Process/Reports', 'Stage-Records', 'Issue-Ledger'):
        target = root / bucket / Path(*parts)
        _output_path(root, target)
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise WorkflowError('first-use bootstrap refuses existing Records tuple')


def _binary(reference, *, name='Codex'):
    if not isinstance(reference, dict) or set(reference) != {'path', 'sha256'}:
        raise WorkflowError('explicit pinned binary required')
    path = Path(reference['path'])
    if not path.is_absolute():
        raise WorkflowError('absolute binary path required')
    for item in (path, *path.parents):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise WorkflowError('linked binary namespace refused')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1024 * 1024 * 1024:
        raise WorkflowError('bounded regular binary required')
    # Installed executables may have package-manager hardlinks. They are never
    # written, and raw bytes are pinned rather than treating the alias as a grant.
    with path.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != reference['sha256']:
        raise WorkflowError(f'{name} binary pin changed')
    return path


# Exact published Owner supplement. A different document cannot activate this schema.
AUTONOMY_AUTHORITY_SHA256 = '5c39b94fa2b2cc44c501a11688c0b35b9cc19f7047599dfab5aad77ed8ed67a5'
SOFT_WINDOW_AUTHORITY_SHA256 = '88040fb045dbc345aa5391817dbd006c93da6e99372f16bd3d512e3a7bda0b91'
OBJECTIVE_AUTHORITY_SHA256 = 'f9f78ddb50a2c134bad0b67f23c401e801f3c022684435bb37605b227351778c'
COLLABORATION_AUTHORITY_SHA256 = '5fe948c38fd608fdd1769927876219e1ce262c69ffe3f424e976de4f753c7e9b'
STAGE_LIFECYCLE_AUTHORITY_SHA256 = '346e41fffaa99801b37f5ac46ce11c9947a1b922bed5e74199c597074cd63c32'
PUBLIC_OBJECTIVE_AUTHORITY_SHA256 = 'a8eaa6d82cb78789f0e2433f314ab4742b8c628ddb90dbd9e17b392cdfa7ab17'


def inspect_config(path, *, expected_sha256, _finite_member=False):
    """Read only, with explicit pins; no writes, factory import or subprocess."""
    _, raw = _pinned({'path': str(path), 'sha256': expected_sha256})
    value = json.loads(raw, object_pairs_hook=unique_json_object)
    required = {'schema_version', 'project', 'stage_id', 'workspace', 'records_root',
                'runtime_root', 'records_tuple', 'stage_authorization_ref',
                'authorities', 'roles', 'policy', 'task_policies', 'grants'}
    if not isinstance(value, dict) or type(value.get('schema_version')) is not int or value['schema_version'] not in (1, 2, 3):
        raise WorkflowError('explicit Codex-only bootstrap schema required')
    autonomous = value['schema_version'] == 3
    forward = value['schema_version'] >= 2
    optional = {'continuation', 'caller_verification_ref', 'codex'}
    if autonomous:
        required.add('governance_policy_ref')
        optional.update({'business_limits', 'api_runtime', 'role_session_policy', 'objective_policy_ref',
                         'development_policy_ref', 'collaboration_policy_ref', 'project_test_python'})
    else:
        required.add('codex')
    if forward:
        required.add('soft_window_policy_ref')
        optional.add('soft_windows')
    if (not required <= value.keys() <= required | optional
            or {'continuation', 'caller_verification_ref'} <= value.keys()):
        raise WorkflowError('explicit Codex-only bootstrap schema required')
    if _finite_member and ({'continuation', 'caller_verification_ref'} & value.keys()):
        raise WorkflowError('a successor uses only the original finite Caller')
    finite = 'continuation' in value or _finite_member
    if autonomous and not finite:
        raise WorkflowError('new governance requires an authorized finite delegation')
    if value.get('role_session_policy', 'stage') not in ('stage', 'fresh'):
        raise WorkflowError('role_session_policy must be stage or fresh')
    api = value.get('api_runtime')
    if 'api_runtime' in value:
        from loommode.roles.deepseek_runtime import MODELS
        required_api = {'executor'} if 'codex' in value else {'driver'}
        if (not isinstance(api, dict) or not required_api <= api.keys() <= required_api | {'executor'}
                or any(not isinstance(model, str) or model not in MODELS for model in api.values())):
            raise WorkflowError('configure one API driver or an independently authorized Executor')
    if 'codex' not in value and not api:
        raise WorkflowError('an explicit primary Runtime is required')
    business_limits = value.get('business_limits', {}) if autonomous else None
    if autonomous and (not isinstance(business_limits, dict)
            or set(business_limits) - {'implementation', 'repair', 'treatment', 'decision_flow'}
            or any(type(limit) is not int or limit < 0 for limit in business_limits.values())):
        raise WorkflowError('business limits require explicit nonnegative per-action counts')
    for key in ('project', 'stage_id'):
        identity(value[key])
    roots = {key: _directory(value[key]) for key in ('workspace', 'records_root', 'runtime_root')}
    if len(set(roots.values())) != 3:
        raise WorkflowError('workspace, Records and runtime roots must differ')
    # Store paths cannot alias a business workspace. A common parent is legal.
    for key in ('records_root', 'runtime_root'):
        if roots['workspace'].is_relative_to(roots[key]) or roots[key].is_relative_to(roots['workspace']):
            raise WorkflowError('business workspace and management stores must be disjoint')
    if roots['records_root'].is_relative_to(roots['runtime_root']) or roots['runtime_root'].is_relative_to(roots['records_root']):
        raise WorkflowError('Records and runtime stores must be disjoint')
    parts = value['records_tuple']
    if not isinstance(parts, list) or len(parts) != 3:
        raise WorkflowError('explicit Records cycle/group/stage tuple required')
    parts = tuple(identity(part) for part in parts)
    if value['stage_id'] != parts[0] + '-' + parts[2]:
        raise WorkflowError('Stage identity and explicit Records tuple disagree')
    from .cli import _process_store
    store = _state_store(roots['runtime_root'], value['project'], value['stage_id'])
    registry_path = roots['runtime_root'] / 'contexts.json'
    registry_temp = registry_path.with_suffix(registry_path.suffix + '.tmp')
    _output_path(roots['runtime_root'], registry_path)
    _output_path(roots['runtime_root'], registry_temp)
    if store.path.exists() or registry_path.exists() or registry_temp.exists():
        raise WorkflowError('first-use bootstrap refuses existing State or Registry; directed upgrade/recovery required')
    # Reject occupied tuple buckets without opening any old documents.
    _empty_records_tuple(roots['records_root'], parts)
    authorities = {}
    if not isinstance(value['authorities'], dict) or not value['authorities']:
        raise WorkflowError('explicit pinned Authority inputs required')
    for ref, entry in value['authorities'].items():
        if not isinstance(ref, str) or not ref.strip():
            raise WorkflowError('invalid Authority reference')
        _, body = _pinned(entry)
        authorities[ref] = body.decode('utf-8-sig')
    if value['stage_authorization_ref'] not in authorities:
        raise WorkflowError('approved Stage Authority is missing')
    if autonomous:
        governance_sha = value['authorities'].get(value['governance_policy_ref'], {}).get('sha256')
        allowed_governance = {AUTONOMY_AUTHORITY_SHA256}
        if 'objective_policy_ref' in value:
            allowed_governance.add(PUBLIC_OBJECTIVE_AUTHORITY_SHA256)
        if governance_sha not in allowed_governance:
            raise WorkflowError('new delegation requires the published governance supplement pin')
    window_policy = None
    if forward:
        ref = value['soft_window_policy_ref']
        windows = value.get('soft_windows', {})
        window_sha = value['authorities'].get(ref, {}).get('sha256') if isinstance(ref, str) else None
        allowed_windows = {SOFT_WINDOW_AUTHORITY_SHA256}
        if 'objective_policy_ref' in value:
            allowed_windows.add(PUBLIC_OBJECTIVE_AUTHORITY_SHA256)
        if (not isinstance(ref, str) or ref == value['stage_authorization_ref']
                or window_sha not in allowed_windows):
            raise WorkflowError('new Stage requires the pinned published soft-window policy')
        if (not isinstance(windows, dict) or not windows.keys() <= {'soft_review', 'soft_acceptance'}
                or any(type(enabled) is not bool for enabled in windows.values())):
            raise WorkflowError('soft windows require explicit boolean settings')
        window_policy = {'authority_ref': ref, 'authority_sha256': window_sha,
                         'config_sha256': expected_sha256,
                         'soft_review': windows.get('soft_review', False),
                         'soft_acceptance': windows.get('soft_acceptance', False)}
        if 'caller_verification_ref' in value and not window_policy['soft_review']:
            raise WorkflowError('the legacy one-Task Caller relay requires an enabled soft review window')
    roles = value['roles']
    if not isinstance(roles, dict) or set(roles) != {'Promoter', 'Constraint', 'Discussant', 'Decision'}:
        raise WorkflowError('four explicit fixed role files required')
    role_paths = {role: _pinned(ref)[0] for role, ref in roles.items()}
    codex = value.get('codex', {})
    binary = None
    if 'codex' in value:
        required_codex = {'binary', 'supported_versions'}
        if (not isinstance(codex, dict) or not required_codex <= codex.keys()
                or codex.keys() - required_codex - {'connect_on_assembly', 'executor_mode'}
                or not isinstance(codex['supported_versions'], list) or not codex['supported_versions']
                or any(not isinstance(v, str) or not v.strip() for v in codex['supported_versions'])):
            raise WorkflowError('explicit pinned Codex binary and allowed versions required')
        executor_mode = codex.get('executor_mode', 'native')
        if executor_mode not in ('native', 'host_bounded') or executor_mode == 'host_bounded' and not finite:
            raise WorkflowError('Host-bounded Executor requires explicit finite continuation configuration')
        binary = _binary(codex['binary'])
    grants = value['grants']
    if (not isinstance(grants, dict) or set(grants) != {'allow_progress', 'allow_owner_events', 'local_commit_authorized'}
            or any(type(v) is not bool for v in grants.values())
            or grants['local_commit_authorized'] and not finite):
        raise WorkflowError('bootstrap requires explicit grants and no automatic Git authorization')
    connect = codex.get('connect_on_assembly', False)
    if type(connect) is not bool or connect and not grants['allow_progress']:
        raise WorkflowError('explicit connection requires actual progress authorization in the canonical binding')
    objective = 'objective_policy_ref' in value
    development, project_tests = None, None
    if 'project_test_python' in value and 'development_policy_ref' not in value:
        raise WorkflowError('a pinned Python interpreter needs the bounded project test capability')
    if 'development_policy_ref' in value:
        from loommode.tools.development import AUTHORITY_SHA256, DevelopmentScope
        from loommode.tools.project_test import ProjectTestSandbox
        ref = value['development_policy_ref']
        if (not objective or not isinstance(ref, str)
                or value['authorities'].get(ref, {}).get('sha256') not in
                   {AUTHORITY_SHA256, PUBLIC_OBJECTIVE_AUTHORITY_SHA256}
                or not isinstance(value.get('continuation'), dict)
                or value['continuation'].get('grant_ref') != value['stage_authorization_ref']
                or binary is None):
            raise WorkflowError('project tools require the published authority and original Owner objective')
        original = json.loads(authorities[value['stage_authorization_ref']], object_pairs_hook=unique_json_object)
        development = DevelopmentScope.parse(original.get('development_paths'))
        python = None
        python_sha = None
        if 'project_test_python' in value:
            pin = value['project_test_python']
            python = _binary(pin, name='Python').resolve(strict=True)
            python_sha = pin['sha256']
            if any(python.parent.is_relative_to(root) or root.is_relative_to(python.parent)
                   for root in roots.values()):
                raise WorkflowError('Python runtime must be disjoint from project and management stores')
        project_tests = ProjectTestSandbox(Path(value['codex']['binary']['path']),
                                          roots['runtime_root'] / 'project-tests', python, python_sha)
    stage_policy = _policy(value['policy'], roots['workspace'], development=development, project_tests=project_tests)
    if project_tests:
        stage_policy.preflight()

    if objective and (not autonomous or not finite or 'codex' not in value or api
            or value['codex'].get('executor_mode') != 'host_bounded'
            or not grants['local_commit_authorized'] or not stage_policy.test_specs
            or value['authorities'].get(value['objective_policy_ref'], {}).get('sha256') not in
               {OBJECTIVE_AUTHORITY_SHA256, PUBLIC_OBJECTIVE_AUTHORITY_SHA256}):
        raise WorkflowError('objective route requires the published policy, bounded tools, fixed tests and local checkpoint permission')
    if 'collaboration_policy_ref' in value:
        ref = value['collaboration_policy_ref']
        if (not objective or not isinstance(ref, str) or value['authorities'].get(ref, {}).get('sha256')
                not in {COLLABORATION_AUTHORITY_SHA256, STAGE_LIFECYCLE_AUTHORITY_SHA256,
                        PUBLIC_OBJECTIVE_AUTHORITY_SHA256}):
            raise WorkflowError('adaptive collaboration requires the published authority and an original Objective')
        if value['authorities'][ref]['sha256'] in {STAGE_LIFECYCLE_AUTHORITY_SHA256, PUBLIC_OBJECTIVE_AUTHORITY_SHA256}:
            from loommode.workflow.governance import stage_tuple
            if parts != stage_tuple(value['stage_id']):
                raise WorkflowError('Stage lifecycle requires the matching Records cycle, Major Phase and Stage')
    pinned_tasks = value['task_policies']
    if not isinstance(pinned_tasks, dict):
        raise WorkflowError('task policies must be an explicit mapping')
    if (objective and pinned_tasks) or (not objective and not pinned_tasks):
        raise WorkflowError('only an explicitly activated objective can derive new Task policies')
    task_policies = {}
    for task, policy in pinned_tasks.items():
        identity(task)
        task_policies[task] = _policy(policy, roots['workspace'], task=task, allow_git=finite)
    if objective:
        stage_policy = replace(stage_policy, stageable_paths=stage_policy.writable_paths)
    elif finite:
        stage_policy = replace(stage_policy,
            stageable_paths=tuple(sorted({path for policy in task_policies.values() for path in policy.stageable_paths})),
            commit_messages=tuple(sorted({message for policy in task_policies.values() for message in policy.commit_messages})))
    for task_policy in task_policies.values():
        task_policy.preflight(bound=stage_policy, check_tests=False)
    verification = None
    if 'caller_verification_ref' in value:
        verification = CallerVerification(value, authorities, task_policies)
    return {'value': value, 'roots': roots, 'parts': parts, 'authorities': authorities,
            'config_pin': {'path': str(Path(path).resolve()), 'sha256': expected_sha256},
            'role_paths': role_paths, 'binary': binary, 'stage_policy': stage_policy,
            'task_policies': task_policies, 'state_store': store, 'registry_path': registry_path,
            'caller_verification': verification, 'soft_window_policy': window_policy, 'business_limits': business_limits}


class CallerVerification:
    """Recheck selected pinned caller facts, not a new permission or budget grant.

    The reviewed bootstrap pin selects the actual approval envelope. Original
    Owner/preparation bytes remain Host-only; only required resource/supplement
    bodies and a derived projection are delivered at the relevant activities.
    """
    activities = frozenset({'TASK_SELECTION', 'CONSTRAINT_DRAFT', 'DISCUSS_NORMAL',
                            'CONSTRAINT_FINALIZE', 'DECISION_MEDIATION'})
    limits = frozenset({'max_run_turns', 'per_turn_seconds', 'total_seconds',
                        'max_additional_charge'})

    @classmethod
    def validate_limits(cls, limits):
        if (not isinstance(limits, dict) or not limits.keys() <= cls.limits
                or any(type(amount) is not int or (amount != 0 if name == 'max_additional_charge' else amount <= 0)
                       for name, amount in limits.items())):
            raise WorkflowError('ordinary subscription limits must be explicit positive bounds or zero additional charge')

    def __init__(self, config, authorities, task_policies):
        self._pins = dict(config['authorities'])
        self._originals = dict(authorities)
        self._ref = config['caller_verification_ref']
        if not isinstance(self._ref, str) or self._ref not in authorities:
            raise WorkflowError('explicit pinned caller verification input required')
        self._input = self._json(authorities[self._ref])
        value = self._input
        fields = {'origin', 'project', 'stage_id', 'task_id', 'workspace', 'caller_id',
                  'resource_ref', 'preparation_ref', 'owner_source_ref', 'supplement_ref',
                  'approved_limits', 'scope'}
        if set(value) != fields or value['origin'] != 'CALLER_VERIFICATION_INPUT':
            raise WorkflowError('explicit caller verification input schema required')
        self._identity = (config['project'], config['stage_id'], value['task_id'],
                          str(Path(config['workspace']).resolve()))
        if value['task_id'] not in task_policies:
            raise WorkflowError('caller verification Task has no current Host policy')
        if (not isinstance(value['caller_id'], str) or not value['caller_id'].strip()
                or not isinstance(value['scope'], list) or not value['scope']
                or any(not isinstance(p, str) for p in value['scope'])
                or len(set(value['scope'])) != len(value['scope'])
                or set(value['scope']) != set(task_policies[value['task_id']].writable_paths)):
            raise WorkflowError('caller verification scope differs from current Host Task policy')
        approved = value['approved_limits']
        self.validate_limits(approved)
        self._refs = [self._ref] + [value[k] for k in
            ('resource_ref', 'preparation_ref', 'owner_source_ref', 'supplement_ref')]
        if (any(not isinstance(ref, str) or ref.startswith('HOST_') or ref not in authorities or ref not in self._pins
                for ref in self._refs) or len(set(self._refs)) != len(self._refs)):
            raise WorkflowError('caller sources require distinct existing formal Authority refs')
        self._required = [value['resource_ref'], value['supplement_ref']]
        self._checked_at = datetime.now(timezone.utc).isoformat()
        self._check(authorities)

    @staticmethod
    def _json(raw):
        try:
            value = json.loads(raw, object_pairs_hook=unique_json_object)
        except (TypeError, ValueError) as exc:
            raise WorkflowError('invalid caller source JSON') from exc
        if not isinstance(value, dict):
            raise WorkflowError('caller source must be an object')
        return value

    def _same_identity(self, value):
        if ((value.get('project'), value.get('stage_id'), value.get('task_id'), value.get('workspace'))
                != self._identity or value.get('caller_id') != self._input['caller_id']):
            raise WorkflowError('caller verification Project/Stage/Task/workspace/caller mismatch')

    def _check(self, authorities):
        for ref in self._refs:
            _, raw = _pinned(self._pins[ref])
            if (raw.decode('utf-8-sig') != self._originals[ref]
                    or authorities.get(ref) != self._originals[ref]):
                raise WorkflowError('caller original Authority bytes changed')
        value = self._input
        self._same_identity(value)
        resource = self._json(authorities[value['resource_ref']])
        fields = {'origin', 'project', 'stage_id', 'task_id', 'workspace', 'caller_id',
                  'owner_source_ref', 'supplement_ref', 'preparation_ref', 'limits',
                  'authorized_at_utc', 'valid_until_utc', 'route'}
        if set(resource) != fields or resource['origin'] != 'OWNER_APPROVED_RESOURCE_AUTHORIZATION':
            raise WorkflowError('actual pinned Owner resource authorization required')
        self._same_identity(resource)
        self.validate_limits(resource['limits'])
        if (any(resource[k] != value[k] for k in ('owner_source_ref', 'supplement_ref', 'preparation_ref'))
                or resource['limits'] != value['approved_limits']
                or resource['route'] != 'existing_chatgpt_subscription_codex_app_server'):
            raise WorkflowError('caller resource sources, approved limits or route mismatch')
        try:
            began = datetime.fromisoformat(resource['authorized_at_utc'])
            until = datetime.fromisoformat(resource['valid_until_utc'])
            now = datetime.now(timezone.utc)
            total = resource['limits'].get('total_seconds')
            valid = (began.tzinfo is not None and until.tzinfo is not None and began <= now < until
                     and (total is None or (until - began).total_seconds() <= total))
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise WorkflowError('caller resource approval expired or has an invalid fixed window')
        preparation = self._json(authorities[value['preparation_ref']])
        if (set(preparation) != {'origin', 'project', 'stage_id', 'task_id', 'workspace',
                                'caller_id', 'scope', 'pins'}
                or preparation['origin'] != 'CALLER_PREPARATION_MANIFEST'
                or preparation['scope'] != value['scope']
                or not isinstance(preparation['pins'], dict) or not preparation['pins']
                or len(preparation['pins']) > 256):
            raise WorkflowError('bounded current caller preparation manifest required')
        self._same_identity(preparation)
        for pin in preparation['pins'].values():
            _pinned(pin)
        return resource, preparation

    def materials(self, state, activity, materials, authorities, *, native=False):
        if native and activity != 'EXECUTOR_IMPLEMENT':
            raise WorkflowError('native caller facts apply only to implementation')
        resource, preparation = self._check(authorities)
        project, stage, task, workspace = self._identity
        if (state.get('project') != project or state.get('stage_id') != stage
                or state.get('task_id') not in (None, task)):
            raise WorkflowError('caller verification differs from current workflow identity')
        result = {key: raw for key, raw in materials.items() if key not in self._refs}
        intent_ref = state.get('formal_task_intent_ref')
        if state.get('task_id') is not None:
            if not intent_ref or intent_ref not in materials:
                raise WorkflowError('caller verification missing original Task Intent')
            intent = self._json(materials[intent_ref])
            if (intent.get('task_id') != task or intent.get('scope') != self._input['scope']
                    or not set(self._required).issubset(intent.get('authority_refs', []))):
                raise WorkflowError('caller verification Task Intent/scope/source binding mismatch')
        if activity in self.activities or state.get('task_id') is not None:
            for ref in self._required:
                result[ref] = authorities[ref]  # Preserve required original Intent sources downstream too.
        if activity not in self.activities and not native:
            return result
        result['HOST_CALLER_VERIFICATION'] = json.dumps({
            'origin': 'HOST_CALLER_VERIFICATION', 'source': 'DERIVED_HOST_REVALIDATION_NOT_A_NEW_GRANT',
            'project': project, 'stage_id': stage, 'task_id': task, 'workspace': workspace,
            'caller_id': self._input['caller_id'], 'intent_ref': intent_ref,
            'context_ref': None, 'approved_limits': resource['limits'], 'scope': self._input['scope'],
            'valid_until_utc': resource['valid_until_utc'], 'admitted_at_utc': self._checked_at,
            'preparation_pins_verified': len(preparation['pins']),
            'legal_evidence_refs': self._required,
            'host_only_source_pins': {ref: self._pins[ref]['sha256'] for ref in self._refs
                                      if ref not in self._required},
            'limits': 'Source pins and scope/expiry were rechecked by Host. Included-usage permission, '
                      'durable resource consumption, Writer, actual tools, Human and Result Gates remain '
                      'separate caller/Host checks. Host-only bodies were not given to this role; '
                      'cite only exact supplied original refs, never this dynamic label.'}, ensure_ascii=False)
        return result

    def bind_context(self, state, activity, materials, authorities, context_ref, registry):
        expected = self.materials(state, activity, materials, authorities)
        if activity not in self.activities:
            return expected
        if materials.get('HOST_CALLER_VERIFICATION') != expected['HOST_CALLER_VERIFICATION']:
            raise WorkflowError('caller verification projection is forged or belongs to an old Context')
        record = registry.get(context_ref)
        from loommode.codex.context import ContextPurpose, FreshnessState
        from loommode.workflow.transitions import Node, TABLE
        metadata = record.activity_metadata or {}
        if (record.thread_id != context_ref or record.purpose != ContextPurpose.READ_ONLY_ROLE
                or record.freshness != FreshnessState.READ_ONLY_ROLE
                or record.tool_profile != 'READ_ONLY_REVIEW'
                or str(Path(record.workspace).resolve()) != self._identity[3]
                or metadata.get('stage') != self._identity[1]
                or metadata.get('role') != TABLE[Node(activity)][0].value):
            raise WorkflowError('caller recipient Context identity/purpose/role mismatch')
        projection = self._json(expected['HOST_CALLER_VERIFICATION'])
        projection['context_ref'] = context_ref
        expected['HOST_CALLER_VERIFICATION'] = json.dumps(projection, ensure_ascii=False)
        return expected


def _policy(value, workspace, *, task=None, allow_git=False, development=None, project_tests=None):
    from loommode.tools.runtime import ToolPolicy, ToolProfile
    from loommode.tools.test_runner import TestSpec
    required = {'readable', 'writable', 'tests'}
    optional = {'max_edit_target_bytes'}
    if task:
        optional.add('required_test_ids')
    if allow_git:
        optional |= {'stageable', 'commit_message', 'allow_no_dev_change'}
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise WorkflowError('bounded policy fields required')
    if any(not isinstance(value[key], list) for key in ('readable', 'writable', 'tests')):
        raise WorkflowError('explicit bounded policy lists required')
    readable = tuple(normalize_relative(p) for p in value['readable'])
    writable = tuple(normalize_relative(p) for p in value['writable'])
    tests = []
    for row in value['tests']:
        if not isinstance(row, dict) or set(row) != {'test_id', 'argv', 'cwd', 'timeout_seconds'}:
            raise WorkflowError('fixed TestSpec fields required')
        if (not isinstance(row['argv'], list) or not row['argv']
                or any(not isinstance(v, str) or not v for v in row['argv'])
                or type(row['timeout_seconds']) not in (int, float) or not 0 < row['timeout_seconds'] <= 600):
            raise WorkflowError('bounded fixed test command required')
        tests.append(TestSpec(identity(row['test_id']), tuple(row['argv']), row['cwd'], row['timeout_seconds']))
    stageable, message = value.get('stageable', []), value.get('commit_message')
    if (not isinstance(stageable, list) or bool(stageable) != (message is not None)
            or message is not None and (not isinstance(message, str) or not message.startswith(f'[{task}] '))):
        raise WorkflowError('checkpoint paths and exact Task-bound message must be specified together')
    required_ids = value.get('required_test_ids')
    if 'required_test_ids' in value and (not isinstance(required_ids, list)
                                        or any(not isinstance(test_id, str) for test_id in required_ids)):
        raise WorkflowError('Task required_test_ids must be an explicit list of registered TestSpec IDs')
    policy = ToolPolicy(workspace, ToolProfile.BOUNDED_DEVELOPMENT, readable, writable,
                        stageable_paths=tuple(normalize_relative(p) for p in stageable), test_specs=tuple(tests),
                        commit_messages=(message,) if message is not None else (),
                        allow_no_dev_change=value.get('allow_no_dev_change', False),
                        required_test_ids=None if required_ids is None else tuple(required_ids),
                        max_edit_target_bytes=value.get('max_edit_target_bytes', 128_000),
                        development=development, project_tests=project_tests)
    policy.preflight(check_tests=False)
    return policy


def _finite_stages(first, *, read_only=False):
    from loommode.workflow.governance import ScopeGrant
    from .finite_caller import read_resource

    value, authority = first['value'], first['authorities']
    inert = (read_only and not value['grants']['allow_progress']
             and not value['grants']['allow_owner_events'])
    if 'codex' in value and not value['codex'].get('connect_on_assembly') and not inert:
        raise WorkflowError('finite bootstrap requires explicit Codex connection activation')
    selected = value['continuation']
    if (not isinstance(selected, dict) or set(selected) != {'grant_ref', 'resource_ref', 'successors'}
            or any(not isinstance(selected[key], str) or selected[key] not in authority
                   for key in ('grant_ref', 'resource_ref'))
            or not isinstance(selected['successors'], list)):
        raise WorkflowError('finite continuation requires pinned parent, resources and ordered successors')
    ref, resource = selected['grant_ref'], selected['resource_ref']
    grant = ScopeGrant.from_authority(ref, authority[ref])
    if (grant.scope not in {'EXPLICIT_BOUNDED_SCOPE', 'OBJECTIVE'} or grant.project != value['project']
            or grant.workspace != str(first['roots']['workspace'])):
        raise WorkflowError('finite continuation requires an exact bounded Project and Workspace grant')
    read_resource(authority[resource], grant, roots=first['roots'], reference=resource,
                  local_commit_authorized=value['grants']['local_commit_authorized'], config=value)
    if grant.scope == 'OBJECTIVE':
        if ('objective_policy_ref' not in value or selected['successors'] or not grant.covers_stage(value['stage_id'])
                or value['stage_authorization_ref'] != grant.authority_ref):
            raise WorkflowError('objective starts from its original Owner grant with no preset successors')
        return [first], grant, resource
    if 'objective_policy_ref' in value:
        raise WorkflowError('objective configuration requires an explicit objective grant')
    stages = [first]
    for pin in selected['successors']:
        path, _ = _pinned(pin)
        stages.append(inspect_config(path, expected_sha256=pin['sha256'], _finite_member=True))
    if tuple(row['value']['stage_id'] for row in stages) != grant.stage_ids:
        raise WorkflowError('finite successor list must match the exact original Stage order')
    covered = set()
    for row in stages:
        current = row['value']
        tasks = {task for task in grant.task_ids if grant.contains(task, stage=current['stage_id'])}
        if (current['project'] != value['project'] or row['roots'] != first['roots']
                or current.get('codex') != value.get('codex') or current['grants'] != value['grants']
                or current.get('api_runtime') != value.get('api_runtime')
                or current.get('role_session_policy', 'stage') != value.get('role_session_policy', 'stage')
                or current.get('schema_version') != value.get('schema_version')
                or row['business_limits'] != first['business_limits']
                or row['authorities'].get(ref) != authority[ref]
                or row['authorities'].get(resource) != authority[resource]
                or current['authorities'][ref] != value['authorities'][ref]
                or current['authorities'][resource] != value['authorities'][resource]
                or not tasks or tasks != set(row['task_policies'])):
            raise WorkflowError('finite Stage roots, caller, Scope, Task policies or permissions differ')
        covered.update(tasks)
    if covered != set(grant.task_ids):
        raise WorkflowError('finite Scope includes Task IDs outside authorized Stage membership')
    return stages, grant, resource


def preflight(path, *, expected_sha256):
    facts = inspect_config(path, expected_sha256=expected_sha256)
    if 'continuation' in facts['value']:
        _finite_stages(facts, read_only=True)
    return {'status': 'BOOTSTRAP_STATIC_READ_ONLY', 'project': facts['value']['project'],
            'stage_id': facts['value']['stage_id'], 'third_party_api': 'DEEPSEEK_CONFIGURED' if facts['value'].get('api_runtime') else 'NOT_CONFIGURED',
            'factory_imported': False, 'state_opened': False, 'writes': 0,
            'codex_authentication': 'NOT_TESTED', 'app_server_protocol': 'NOT_TESTED',
            'models': 'NOT_TESTED', 'writability': 'NOT_TESTED_READ_ONLY',
            'task_result_gate': 'NOT_RUN', 'runtime_host': 'NOT_ASSEMBLED'}


def create_host(path, *, expected_sha256, canonical_context):
    """Called only by the reviewed hash-pinned factory under its original lease."""
    from loommode.codex.adapter import AdapterConfig, ThinCodexAdapter
    from loommode.codex.app_server import BinaryPolicy
    from loommode.codex.context import ContextRegistry
    from loommode.tools.runtime import ToolPolicy, ToolProfile
    from loommode.roles.runtime import RoleRuntime, current_verified_profiles
    from loommode.workflow.executor import ExecutorRuntime
    from loommode.workflow.engine import WorkflowEngine
    from loommode.workflow.state import WorkflowState
    from loommode.workflow.transitions import Role
    from .cli import _process_store
    from .decision import DecisionEntry
    from .driver import DecisionHost
    from .state_view import StateProjection
    facts = inspect_config(path, expected_sha256=expected_sha256)
    value, roots = facts['value'], facts['roots']
    finite = _finite_stages(facts) if 'continuation' in value else None
    binding = canonical_context._binding
    if finite and 'implementation' in binding:
        from loommode.workflow.implementation import CODEX_APP_SERVER
        from .implementation import implementation_options
        if implementation_options(binding['implementation'])[0].backend != CODEX_APP_SERVER:
            raise WorkflowError('finite continuation requires the ordinary Codex App Server implementation route')
    authority_text = facts['authorities'][value['stage_authorization_ref']]
    if (binding['project'] != value['project'] or binding['stage_id'] != value['stage_id']
            or Path(binding['workspace']).resolve() != roots['workspace']
            or binding['stage_authorization_ref'] != value['stage_authorization_ref']
            or binding['stage_authorization_sha256'] != hashlib.sha256(authority_text.encode('utf-8')).hexdigest()
            or binding['grants'] != value['grants']):
        raise WorkflowError('factory configuration and canonical Authority binding disagree')
    adapter = executor_adapter = api_adapter = engine = None
    try:
        registry = _registry(roots['runtime_root'], facts['registry_path'])
        api = value.get('api_runtime')
        if api:
            if not binding['grants']['allow_progress']:
                raise WorkflowError('API assembly requires explicit live progress authorization')
            from loommode.roles.deepseek_runtime import DeepSeekAdapter
            from .finite_caller import read_resource
            _, grant, resource_ref = finite
            resource, _, _ = read_resource(facts['authorities'][resource_ref], grant, roots=roots,
                reference=resource_ref, local_commit_authorized=value['grants']['local_commit_authorized'], config=value)
            ledger = _output_path(roots['runtime_root'], roots['runtime_root'] / 'deepseek-accounting')
            api_adapter = DeepSeekAdapter(roots['workspace'], registry, ledger, canonical_context.writer_lease,
                                         set(api.values()), Path(resource['api_credential_path']))
        def codex_adapter():
            owned = ThinCodexAdapter.from_binary(
                binary_policy=BinaryPolicy(_binary(value['codex']['binary']) if finite else facts['binary'],
                                           tuple(value['codex']['supported_versions'])),
                process_cwd=roots['workspace'], allowed_workspace_roots=(roots['workspace'],), registry=registry,
                config=AdapterConfig(
                    executor_workspace_development=value['codex'].get('executor_mode', 'native') == 'native',
                    host_bounded_development=value['codex'].get('executor_mode') == 'host_bounded',
                    native_host_edits=(value['schema_version'] == 3
                                       and value['codex'].get('executor_mode', 'native') == 'native'),
                    default_turn_deadline_seconds=None if finite else 420),
                without_app_tools_bridge=True)
            if finite:
                owned.client.launch_preflight = lambda: _binary(value['codex']['binary'])
            return owned

        codex = value.get('codex')
        stage_sessions = bool(codex and value['schema_version'] == 3
            and value.get('role_session_policy', 'stage') == 'stage'
            and codex['supported_versions'] == ['0.160.1'])
        adapter = codex_adapter() if codex else api_adapter
        executor_adapter = api_adapter or (codex_adapter() if stage_sessions else adapter)
        stage_roles = []

        def assemble(row, *, deferred=False):
            current = row['value']
            from loommode.roles.runtime import ModelProfiles
            from loommode.roles.explanation import OWNER_STATUS_EXPLANATION
            from loommode.workflow.transitions import Node

            def profiles_for(model=None):
                if model is None:
                    return current_verified_profiles()
                profile = (model, 'none')
                return ModelProfiles({**{node.value: profile for node in Node}, OWNER_STATUS_EXPLANATION: profile}, {profile})

            driver_profile = profiles_for(api.get('driver') if api else None)
            executor_profile = profiles_for((api.get('executor') or api.get('driver')) if api else None)
            stage_policy = row['stage_policy']
            explicit_tests = 'objective_policy_ref' in current or any(
                policy.required_test_ids is not None for policy in row['task_policies'].values())
            if explicit_tests:
                from dataclasses import replace
                stage_policy = replace(stage_policy, preflight_test_commands=False)
            role_policy = (stage_policy.read_only() if stage_policy.development is not None else
                ToolPolicy(roots['workspace'], ToolProfile.READ_ONLY_REVIEW, stage_policy.readable_paths,
                           test_specs=() if explicit_tests else stage_policy.test_specs))
            roles = RoleRuntime(adapter, {Role(k): v for k, v in row['role_paths'].items()},
                                role_policy, driver_profile, current['stage_id'],
                                fresh_sessions=current.get('role_session_policy') == 'fresh' and bool(codex))
            stage_roles.append(roles)
            executor = ExecutorRuntime(executor_adapter, stage_policy, row['task_policies'], executor_profile,
                                       retire_developer_after_task=finite is not None)
            artifacts = _process_store(roots['records_root'], current['project'], current['stage_id'], row['parts'],
                                       namespace_guard=lambda path: _output_path(roots['records_root'], path))
            collaboration_ref = current.get('collaboration_policy_ref')
            lifecycle = current['authorities'].get(collaboration_ref, {}).get('sha256') in {
                STAGE_LIFECYCLE_AUTHORITY_SHA256, PUBLIC_OBJECTIVE_AUTHORITY_SHA256}
            bound = WorkflowEngine(WorkflowState(current['project'], current['stage_id']), row['state_store'],
                                   artifacts, roles, executor, row['authorities'],
                                   stage_authorization_ref=current['stage_authorization_ref'],
                                   local_commit_authorized=current['grants']['local_commit_authorized'],
                                   scope_grant_refs=(finite[1].authority_ref,) if finite else (),
                                   soft_window_policy=row['soft_window_policy'],
                                   defer_initial_state=deferred, business_limits=row['business_limits'],
                                   collaboration_policy_ref=collaboration_ref, stage_lifecycle_enabled=lifecycle)
            bound.distinct_runtime_binding = executor_adapter is not adapter
            bound.caller_verification = row['caller_verification']
            bound.finite_continuation = finite is not None
            roles.caller_verification = row['caller_verification']
            roles.caller_verification_authorities = bound.authority
            return bound

        engine = assemble(facts)
        entry = DecisionEntry(StateProjection(project=value['project'], stage_id=value['stage_id'],
            workspace=roots['workspace'], artifacts=engine.artifacts, registry=registry,
            state_provider=lambda: engine.state, source_ref=str(facts['state_store'].path),
            authority_materials=engine.authority, is_busy=lambda: engine._busy))
        host = canonical_context.register_host(DecisionHost(entry, engine,
            allow_progress=value['grants']['allow_progress'], allow_owner_events=value['grants']['allow_owner_events']))
        if finite:
            from .finite_caller import FiniteCaller
            stages, grant, resource = finite
            for stage in stages[1:]:
                host.register_stage_candidate(assemble(stage, deferred=True), deferred=True)
            caller = host.finite_caller = FiniteCaller(host, stages, grant, resource)
            if grant.scope == 'OBJECTIVE':
                from loommode.workflow.governance import stage_tuple

                def assemble_objective_successor(stage_id):
                    parts = stage_tuple(stage_id)
                    _empty_records_tuple(roots['records_root'], parts)
                    row = {**facts, 'value': {**value, 'stage_id': stage_id, 'records_tuple': list(parts)},
                           'parts': parts, 'task_policies': {},
                           'state_store': _state_store(roots['runtime_root'], value['project'], stage_id)}
                    candidate = assemble(row, deferred=True)
                    if stage_sessions:
                        candidate.roles.stage_session_run_id = caller.run_id
                    return candidate, row

                host.objective_successor_factory = assemble_objective_successor
                engine.objective_completed_stages = lambda: tuple(row['stage_id'] for row in host._completed_stages)
            if stage_sessions:
                for roles in stage_roles:
                    roles.stage_session_run_id = caller.run_id
            def account_turn(selected):
                original = selected.run_turn
                selected.run_turn = lambda **kwargs: caller.run_turn(selected, original, **kwargs)

            for selected in engine.owned_adapters():
                account_turn(selected)
            if engine.business_limits is not None:
                engine.check_operation = caller.check_git_boundary
                engine.observe_blocked_operation = caller.observe_blocked_operation
            if api_adapter:
                api_adapter.connect()  # Load credentials only, without any provider dispatch.
                api_adapter.client.check_authority = lambda: caller.check(capacity=False)
        else:
            from .finite_caller import check_ordinary_usage
            host.ordinary_usage_preflight = lambda: check_ordinary_usage(adapter)
            original = adapter.run_turn

            def ordinary_turn(**kwargs):
                if host.ordinary_usage_preflight is not None:
                    host.ordinary_usage_preflight()
                return original(**kwargs)
            adapter.run_turn = ordinary_turn
        if value.get('codex', {}).get('connect_on_assembly', False):
            # Ownership and cleanup registration precede any app-server launch.
            # The explicit flag selects behavior; actual Stage/Task authority and
            # canonical grants remain the source of permission.
            for selected in engine.owned_adapters():
                if selected is not api_adapter:
                    selected.connect()
        return host
    except BaseException:
        if canonical_context.host is not None:
            # Original canonical failure cleanup now owns the registered Host;
            # it retains the Writer lease if closure cannot be proved.
            raise
        if engine is not None:
            engine.close_resources()
        else:
            for selected in dict.fromkeys((adapter, executor_adapter, api_adapter)):
                if selected is not None:
                    selected.close()
        raise
