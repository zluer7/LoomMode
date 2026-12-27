"""Locally selected bindings and their existing prepared delegation, if any."""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from loommode.workflow.errors import WorkflowError
from loommode.workflow.governance import ScopeGrant

from .bootstrap import CallerVerification, _pinned, _regular, preflight
from .canonical import _json, validate_binding
from .ownership import runtime_preflight


def pin(path):
    path = _regular(path)
    return {'path': str(path.resolve(strict=True)), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


class Profile:
    def __init__(self, index: int, path: Path):
        selected = pin(path.absolute())
        data = _json(_pinned(selected)[1])
        setup = data if data.get('origin') == 'FINITE_SETUP_CONFIGURATION_ONLY' else None
        self.binding_pin = setup['binding'] if setup else selected
        self.binding = self.checked_binding()
        self.id = str(index)
        self.endpoint = Path(runtime_preflight(self.binding['workspace'])['runtime_directory']) / 'endpoint.json'
        self.config_pin = None
        self.finite = None
        self.preview = {'id': self.id, 'project': self.binding['project'], 'workspace': self.binding['workspace'],
                        'label': Path(selected['path']).parent.name, 'initial_stage': self.binding['stage_id'],
                        'start_ready': False}
        if setup:
            self._prepare(setup)

    def checked_binding(self):
        return validate_binding(_json(_pinned(self.binding_pin)[1]))

    def _prepare(self, setup):
        # Existing setup fixes CONFIG in the already pinned factory. Read that
        # literal for presentation. The canonical Host is the only importer.
        factory = ast.parse(_pinned(self.binding['factory'])[1])
        literals = [item.value for item in factory.body if isinstance(item, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == 'CONFIG' for target in item.targets)]
        if len(literals) != 1:
            raise WorkflowError('prepared binding has no pinned bootstrap literal')
        self.config_pin = ast.literal_eval(literals[0])
        config = _json(_pinned(self.config_pin)[1])
        continuation = config['continuation']
        ref = continuation['grant_ref']
        authority_pin = config['authorities'][ref]
        authority = _pinned(authority_pin)[1].decode('utf-8-sig')
        grant = ScopeGrant.from_authority(ref, authority)
        binding = self.binding
        if (grant.workspace != binding['workspace'] and Path(grant.workspace).resolve() != Path(binding['workspace']).resolve()
                or grant.project != binding['project'] or config['stage_id'] != binding['stage_id']
                or config['grants'] != binding['grants'] or config['schema_version'] != 3):
            raise WorkflowError('prepared profile does not match the trusted canonical binding')
        resource_pin = config['authorities'][continuation['resource_ref']]
        resource = _json(_pinned(resource_pin)[1])
        CallerVerification.validate_limits(resource['limits'])
        from loommode.roles.deepseek_runtime import MODELS
        api = config.get('api_runtime', {})
        if (set(api) - {'driver', 'executor'} or any(model not in MODELS for model in api.values())
                or resource['route'] not in {'existing_chatgpt_subscription_codex_app_server',
                    'codex_app_server_with_deepseek_executor', 'deepseek_chat'}):
            raise WorkflowError('unsupported prepared runtime route')
        self.start_after = datetime.fromisoformat(resource['authorized_at_utc'])
        self.start_until = datetime.fromisoformat(resource['valid_until_utc'])
        self.runtime_root = Path(config['runtime_root'])
        self.finite = {'scope': 'objective' if grant.scope == 'OBJECTIVE' else 'explicit_bounded_scope', 'scope_id': grant.scope_id,
                       'authority_ref': grant.authority_ref, 'authority_sha256': grant.authority_sha256}
        stage_pin = config['authorities'][config['stage_authorization_ref']]
        goal = _pinned(stage_pin)[1].decode('utf-8-sig').strip()
        digest = hashlib.sha256(json.dumps([self.binding_pin, self.config_pin], sort_keys=True).encode()).hexdigest()
        self.preview.update(label=grant.scope_id, fingerprint=digest, goal=goal[:2500],
            scope=grant.scope, stages=grant.stage_ids or [binding['stage_id']], tasks=grant.task_ids,
            runtime=resource['route'], codex_versions=config.get('codex', {}).get('supported_versions', []),
            api_models=api, valid_until=resource['valid_until_utc'], limits=resource['limits'],
            business_limits={key: limit for key, limit in config.get('business_limits', {}).items()
                             if key in {'implementation', 'repair', 'treatment', 'decision_flow'} and type(limit) is int},
            soft_windows={key: enabled for key, enabled in config.get('soft_windows', {}).items()
                          if key in {'soft_review', 'soft_acceptance'} and type(enabled) is bool},
            role_policy=config.get('role_session_policy', 'stage')
            if config.get('codex', {}).get('supported_versions') == ['0.160.1'] else 'compatible',
            start_ready=setup['active'] is True and binding['grants']['allow_progress'])

    def can_start(self):
        return self.preview['start_ready'] and self.start_after <= datetime.now(timezone.utc) < self.start_until

    def used(self):
        return bool(self.finite and (self.runtime_root / 'finite-accounting').exists())

    def check_first_use(self):
        if not self.can_start() or self.used():
            raise WorkflowError('当前配置不具备首次启动条件，请核对有效授权或连接原 Host。')
        preflight(self.config_pin['path'], expected_sha256=self.config_pin['sha256'])
