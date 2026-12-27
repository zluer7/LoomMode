"""One live subscription allowance for a hash-pinned, finite delegation."""
from datetime import datetime, timezone
import hashlib
import time
from threading import RLock
from uuid import uuid4

from loommode.codex.errors import LoomModeError
from loommode.tools.git import require_clean_inventory
from loommode.workflow.errors import HostOperationBlocked, WorkflowError
from loommode.workflow.transitions import Node
from .bootstrap import CallerVerification, _empty_records_tuple, _output_path, _pinned
from .dispatch_accounting import DispatchAccounting, digest, publish


def check_ordinary_usage(adapter):
    client = adapter.client
    if adapter.runtime_metadata().get('auth_mode') != 'chatgpt':
        raise WorkflowError('ordinary subscription required before model dispatch')
    quota = client.request('account/rateLimits/read',
                           {'supportsLunaReserve': False, 'excludeResetCreditDetails': True}, timeout=60)
    if adapter.client is not client or not isinstance(quota, dict) or quota.get('ordinaryUsageAllowed') is not True:
        raise WorkflowError('ordinary usage admission unavailable before model dispatch')
    return quota


def read_resource(raw, grant, *, roots, reference, local_commit_authorized, config=None):
    api = (config or {}).get('api_runtime')
    route = ('codex_app_server_with_deepseek_executor' if 'codex' in config else 'deepseek_chat'
             ) if api else 'existing_chatgpt_subscription_codex_app_server'
    value = CallerVerification._json(raw)
    fields = {'origin', 'project', 'workspace', 'scope_ref', 'scope_sha256', 'caller_id',
              'authorized_at_utc', 'valid_until_utc', 'limits', 'route', 'local_commit_authorized',
              'records_root', 'runtime_root'}
    if api:
        fields |= {'api_models', 'api_credential_path'}
    if (set(value) != fields or value['origin'] != 'OWNER_FINITE_RUN_RESOURCES'
            or (value['project'], value['workspace'], value['scope_ref'], value['scope_sha256'])
            != (grant.project, grant.workspace, grant.authority_ref, grant.authority_sha256)
            or not isinstance(value['caller_id'], str) or not value['caller_id'].strip()
            or value['route'] != route
            or any(value[key] != str(roots[key]) for key in ('records_root', 'runtime_root'))
            or value['local_commit_authorized'] is not local_commit_authorized
            or reference == grant.authority_ref):
        raise WorkflowError('finite Caller resources do not match the original Owner Scope/Git binding')
    CallerVerification.validate_limits(value['limits'])
    if api:
        from pathlib import Path
        from .bootstrap import _regular
        names = value['api_models']
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names) or sorted(names) != sorted(set(api.values())):
            raise WorkflowError('API models must match the explicit Owner resource')
        if 'codex' in config and value['limits']:
            raise WorkflowError('mixed Runtime numeric limits need a verified common accounting policy')
        path = value['api_credential_path']
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise WorkflowError('API resource requires an explicit credential location')
        credential = _regular(Path(path)).resolve(strict=True)
        if any(credential.is_relative_to(root) for root in roots.values()):
            raise WorkflowError('API credentials must be outside business and management roots')
    try:
        start, expiry = (datetime.fromisoformat(value[key]) for key in ('authorized_at_utc', 'valid_until_utc'))
        total = value['limits'].get('total_seconds')
        if (not start.tzinfo or not expiry.tzinfo or not start < expiry
                or total is not None and (expiry - start).total_seconds() > total):
            raise ValueError('invalid allowance interval')
    except (TypeError, ValueError) as exc:
        raise WorkflowError('finite Caller requires valid original resource times') from exc
    return value, start, expiry


class FiniteCaller(DispatchAccounting):
    def __init__(self, supervisor, facts, grant, resource_ref):
        self.host, self.grant, self.run_id = supervisor.host, grant, supervisor.run_id
        self.stages = {row['value']['stage_id']: row for row in facts}
        first = facts[0]
        self.resource_pin = first['value']['authorities'][resource_ref]
        self.resource, self.start, self.expiry = read_resource(first['authorities'][resource_ref], grant, roots=first['roots'],
            reference=resource_ref, local_commit_authorized=self.host.engine.commit_authorized, config=first['value'])
        self.deadline = time.monotonic() + (self.expiry - datetime.now(timezone.utc)).total_seconds()
        self.directory = _output_path(first['roots']['runtime_root'],
                                      first['roots']['runtime_root'] / 'finite-accounting')
        self.lock = RLock()
        self._reserved = self._claimed = 0
        self._git_task_start = None
        self.directory.mkdir()
        self.identity_pin = publish(self.directory / 'identity.json', {'origin': 'FINITE_CALLER_ACCOUNTING',
            'run_id': self.run_id, 'grant': grant.as_dict(), 'resource': self.resource_pin,
            'configs': {stage: row['config_pin'] for stage, row in self.stages.items()}})

    def check(self, *, successor=None, capacity=True):
        engine = self.host.engine
        lease = getattr(engine, '_workspace_writer_lease', None)
        if (lease is None or not lease.held or lease.owner is not engine or engine.grant() != self.grant
                or self.host.stop_requested or (engine.state.stage_closed and successor is None)):
            raise WorkflowError('finite Caller lost its original live Scope/Writer or reached a stop')
        maximum = self.resource['limits'].get('max_run_turns')
        if (not self.start <= datetime.now(timezone.utc) < self.expiry or time.monotonic() >= self.deadline
                or capacity and maximum is not None and self._reserved >= maximum):
            raise WorkflowError('finite Caller authorization expired or call allowance exhausted')
        _pinned(self.identity_pin)
        for stage in (engine.state.stage_id, successor) if successor is not None else (engine.state.stage_id,):
            facts = self.stages.get(stage)
            if facts is None:
                raise WorkflowError('finite Caller Stage has no pinned configuration')
            if stage == successor:
                _empty_records_tuple(facts['roots']['records_root'], facts['parts'])
            _pinned(facts['config_pin'])
            for pin in facts['value']['roles'].values():
                _pinned(pin)
            for ref, pin in facts['value']['authorities'].items():
                if _pinned(pin)[1].decode('utf-8-sig') != facts['authorities'][ref]:
                    raise WorkflowError('finite Caller original Authority changed')
            if stage == engine.state.stage_id and any(engine.authority.get(ref) != raw
                                                       for ref, raw in facts['authorities'].items()):
                raise WorkflowError('finite Caller current Authority differs from pinned inputs')
        self.events()

    def check_git_boundary(self, *, activity=None):
        engine = self.host.engine
        state = engine.state
        activity = activity or state.current_node
        if not engine.commit_authorized or activity not in {
            Node.EXECUTOR_IMPLEMENT, Node.COMMIT_AUTHORIZATION, Node.EXECUTOR_LOCAL_COMMIT,
        }:
            return
        policy = engine.executor._task_policy(state.task_id)
        paths = policy.write_scope() if policy.development is not None else policy.stageable_paths
        if not paths:
            raise WorkflowError('finite Git requires exact checkpoint paths for the selected Task')
        key = (state.stage_id, state.task_id, state.formal_task_intent_ref)
        start = self._git_task_start
        if activity == Node.EXECUTOR_IMPLEMENT and start and start[0] == key:
            return  # Same Task repair keeps the original clean boundary.
        try:
            git = policy.git_runtime()
            current = git.inventory(exact_untracked=True)
            if activity == Node.EXECUTOR_IMPLEMENT:
                require_clean_inventory(current, workspace=str(git.workspace), scope=list(paths), allow_new_paths=True)
                self._git_task_start = (key, current)
                return
        except LoomModeError as exc:
            raise WorkflowError('finite Git requires a readable, clean Task-start inventory and exact checkpoint scope') from exc
        if not start or start[0] != key or any(current[field] != start[1][field]
                for field in ('workspace', 'branch', 'head', 'index', 'tracked', 'flags')):
            raise WorkflowError('finite Git checkpoint differs from the original Task-start HEAD/branch/index')
        if policy.development is not None:
            paths = git.project_changes(current, policy.filesystem())
            git = policy.git_runtime(paths)
        elif any(not row.startswith((' M ', ' D ', ' T ', '?? ')) or row[3:] not in paths
                 for row in current['status'].split('\0') if row):
            raise WorkflowError('finite Git checkpoint contains changes outside the exact approved paths')
        if engine.business_limits is not None and any(current['status'].split('\0')):
            readiness = git.stage_readiness(list(paths))
            facts = {'operation': 'CHECKPOINT', **readiness, 'head': current['head'], 'index': current['index']}
            if not readiness['ready']:
                raise HostOperationBlocked('PRE_DISPATCH', 'Git cannot prepare the accepted checkpoint', facts=facts)
            return facts

    def observe_blocked_operation(self, operation):
        """Read the current mechanical precondition, without dispatching the operation."""
        state = self.host.engine.state
        if (operation['phase'] != 'PRE_DISPATCH' or operation['facts'].get('operation') != 'CHECKPOINT'
                or operation['activity'] not in {Node.COMMIT_AUTHORIZATION.value, Node.EXECUTOR_LOCAL_COMMIT.value}
                or (operation['stage_id'], operation['task_id'], operation['acceptance_ref'])
                != (state.stage_id, state.task_id, state.acceptance_ref)):
            return None
        try:
            facts = self.check_git_boundary(activity=operation['activity'])
        except HostOperationBlocked as problem:
            facts = problem.facts
        except (WorkflowError, LoomModeError, OSError):
            facts = None
        return {'observed_at': datetime.now(timezone.utc).isoformat(),
                'facts': facts or {'ready': None, 'reason': 'READINESS_UNVERIFIED'}}

    def run_turn(self, adapter, original, **kwargs):
        with self.lock:
            self.check()
            engine = self.host.engine
            thread = kwargs['thread_id']
            context = adapter.registry.get(thread)
            if (context.owner_id != adapter.owner_id or context.workspace != self.grant.workspace
                    or (context.activity_metadata or {}).get('stage') != engine.state.stage_id
                    or context.resource_state.value not in {'ACTIVE', 'RETAINED'}):
                raise WorkflowError('finite Caller requires its currently owned Context')
            quota = self.check_usage(adapter)
            self.check()
            identity = uuid4().hex
            activity = {'stage_id': engine.state.stage_id, 'task_id': engine._active_task(),
                        'activity': engine.state.current_node, 'context_ref': thread,
                        'prompt_sha256': hashlib.sha256(kwargs['prompt'].encode()).hexdigest()}
            metadata = context.activity_metadata or {}
            session_run = metadata.get('stage_session_run_id')
            if session_run is not None and (session_run != self.run_id
                    or context.purpose.value != 'read_only_role'
                    or metadata.get('role') != engine.roles.active_role_for(Node(activity['activity']), thread)):
                raise WorkflowError('standing session does not match the current Run and role activity')
            observe_turn = bool(getattr(engine.roles, 'stage_session_run_id', None))
            if self.resource['route'] != 'existing_chatgpt_subscription_codex_app_server':
                activity['provider'] = adapter.runtime_metadata().get('provider', 'codex')
                activity['runtime'] = getattr(adapter, 'runtime_backend', 'codex_app_server')
            self.append('reserve', identity, ordinal=self._reserved + 1, **activity)
            self._reserved += 1
            self.append('claim', identity, quota_sha256=digest(quota), **activity)
            self._claimed += 1
            self.check(capacity=False)
            deadline = self.deadline - time.monotonic()
            maximum = self.resource['limits'].get('per_turn_seconds')
            if maximum is not None:
                deadline = min(deadline, maximum)
            if kwargs.get('deadline_seconds') is not None:
                deadline = min(deadline, kwargs['deadline_seconds'])
            kwargs['deadline_seconds'] = deadline
        result = original(**kwargs)
        if observe_turn and result.turn_id and result.thread_id == thread:
            # Optional native receipt, separate from the authoritative reserve/claim chain.
            try:
                publish(self.directory / f'turn-{identity}.json', {
                    **{key: activity[key] for key in ('stage_id', 'task_id', 'activity', 'context_ref')},
                    'reservation_id': identity, 'turn_id': result.turn_id, 'purpose': context.purpose.value,
                    'role': metadata.get('role'), 'standing_session': session_run is not None,
                    'terminal_status': result.terminal_status, 'elapsed_ms': result.elapsed_ms})
            except (OSError, WorkflowError):
                pass
        return result

    def check_usage(self, adapter=None):
        if adapter is None:
            from loommode.workflow.transitions import Role, TABLE
            engine = self.host.engine
            node = Node(engine.state.current_node)
            adapter = engine.executor.adapter if node in TABLE and TABLE[node][0] == Role.EXECUTOR else engine.roles.adapter
        if getattr(adapter, 'runtime_backend', None) == 'deepseek_chat':
            if self.resource['route'] == 'existing_chatgpt_subscription_codex_app_server':
                raise WorkflowError('DeepSeek dispatch has no authorized API resource')
            adapter.client.assert_dispatch()
            return {'provider': 'deepseek', 'route': self.resource['route'], 'authority': self.resource_pin['sha256']}
        if self.resource['route'] == 'deepseek_chat':
            raise WorkflowError('Codex dispatch has no authorized subscription route')
        return check_ordinary_usage(adapter)

    def snapshot(self):
        with self.lock:
            return {'run_id': self.run_id, 'reserved': self._reserved, 'claimed': self._claimed,
                    'max_run_turns': self.resource['limits'].get('max_run_turns'),
                    'ledger_head_sha256': self._head, 'events': self._event_count,
                    'valid_until_utc': self.resource['valid_until_utc']}
