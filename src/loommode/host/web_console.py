"""Loopback browser console for an independently owned canonical Host."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from threading import Lock
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import webbrowser

from loommode.workflow.errors import WorkflowError
from loommode.workflow.transitions import Node, TABLE

from .canonical import _json, attach_canonical
from .web_profiles import Profile

ASSETS = Path(__file__).with_name('web_assets')
GATE_ACTIONS = {'COMPLETE_STAGE_REVIEW', 'APPROVE_STAGE', 'REJECT_STAGE',
                'REQUEST_MORE_WORK', 'RESOLVE_HUMAN_BLOCK'}


def reports(facts):
    output = {}

    def add(label, ref):
        if isinstance(ref, str) and '#sha256=' in ref:
            raw, _, key = ref.rpartition('#sha256=')
            if len(key) == 64 and Path(raw).suffix.lower() == '.md':
                output.setdefault(key, {'label': label, 'reference': ref, 'id': key})

    task = facts.get('task', {})
    for name, row in task.get('formal_refs', {}).items():
        if row['verification'] == 'VERIFIED':
            add(name, row['reference'])
    notice = facts.get('owner_notice') or {}
    if notice.get('verification') == 'VERIFIED':
        add('DECISION_NOTICE', notice['reference'])
    governance = facts.get('governance', {})
    add('STAGE_KNOWLEDGE', governance.get('knowledge_ref'))
    for ref in facts.get('gate', {}).get('stage_record_refs', []):
        add('STAGE_RECORD', ref)
    for stage in facts.get('managed_run', {}).get('completed_stages', []):
        add('STAGE_KNOWLEDGE', stage.get('knowledge_ref'))
        for ref in stage.get('stage_record_refs', []):
            add('STAGE_RECORD', ref)
    for row in facts.get('evidence', []):
        if row.get('verification') == 'VERIFIED' and row.get('record_kind') in {'EXECUTION_REPORT', 'INDEPENDENT_REVIEW', 'ACCEPTANCE'}:
            add(row['record_kind'], row['reference'])
    return output


def public_state(raw, profile):
    facts = raw.get('facts', {})
    canonical = raw.get('canonical_entry', {})
    managed = facts.get('managed_run', {})
    activity = facts.get('activity', {})
    task = facts.get('task', {})
    gate = facts.get('gate', {})
    node = facts.get('node')
    active_event = activity.get('in_flight') or node
    actor = TABLE.get(Node(active_event)) if active_event in Node._value2member_map_ else None
    notice = facts.get('owner_notice') or {}
    contexts = []
    for role, value in facts.get('contexts', {}).items():
        if value.get('verification') == 'VERIFIED':
            row = value['record']
            metadata = row['activity_metadata'] or {}
            if not metadata.get('stage_session_run_id'):
                contexts.append({'role': role, 'stage': facts['stage_id'], 'thread_id': row['thread_id'],
                                 'turn_id': row['last_turn_id'], 'state': row['resource_state'], 'model': row['model']})
    checkpoints = {task_id: row['disposition'] for task_id, row in facts.get('checkpoints', {}).items()
                   if row['verification'] == 'VERIFIED'}
    stages = []
    for row in managed.get('completed_stages', []):
        stages.append({'stage': row['stage_id'], 'tasks': list(row['checkpoints'])})
    events = [{key: row.get(key) for key in ('sequence', 'node', 'status')} for row in managed.get('events', [])
              if row.get('status') == 'RETIRED' and row.get('node')]
    available = facts.get('availability') == 'AVAILABLE'
    started = bool(managed.get('binding'))
    grants = profile.binding['grants']
    operable = available and canonical.get('lease_status') == 'HELD'
    can_decide = operable and not managed.get('in_flight') and not activity.get('in_flight')
    return {'connection': 'LIVE' if available else 'STATUS_UNAVAILABLE', 'run': canonical.get('supervisor_run_id'),
            'observed_at': facts.get('observed_at'), 'revision': raw.get('revision'),
            'stage': facts.get('stage_id'), 'task': task.get('task_id'), 'goal': task.get('goal'),
            'phase': managed.get('phase'), 'node': node, 'status': facts.get('status'),
            'activity': activity.get('status'), 'role': actor[0].value if actor else None,
            'writer': canonical.get('lease_status'), 'cursor': managed.get('update_cursor'),
            'claims': (managed.get('dispatch_accounting') or {}).get('claimed'),
            'sessions': facts.get('standing_sessions', []) + contexts,
            'notice': {key: notice.get(key) for key in ('kind', 'body', 'verification')},
            'attention': gate.get('reason') or managed.get('failure') or managed.get('progress_block'),
            'gate': gate.get('kind'), 'completed_stages': stages, 'checkpoints': checkpoints,
            'reports': list(reports(facts).values()), 'events': events,
            'controls': {'start': operable and not started and node == 'STAGE_START' and profile.can_start(),
                         'pause': operable and grants['allow_owner_events'] and started and managed.get('accepting_events')
                         and node not in {'HUMAN_BLOCK', 'RECOVERY_REQUIRED', 'COMPLETED', 'FAILED'},
                         'resume': can_decide and started and managed.get('automatic') and bool(managed.get('progress_block'))
                         and not gate.get('kind') and not managed.get('failure'),
                         'close': canonical.get('lease_status') == 'HELD',
                         'gate': [event for event in gate.get('available_events', []) if event in GATE_ACTIONS]
                         if can_decide and grants['allow_owner_events'] else []}}


class Console:
    def __init__(self, entry: Path, profiles: list[Profile]):
        self.entry = entry
        self.profiles = {profile.id: profile for profile in profiles}
        self.operations = Lock()
        self.mobile_tests = Lock()
        self.mobile_sender = None

    @staticmethod
    def connect(profile, *, safety=False):
        return attach_canonical(profile.checked_binding(), profile.endpoint, safety_only=safety)

    @staticmethod
    def mobile_store(profile):
        from loommode.plugins.mobile_notification.settings import Store
        binding = profile.checked_binding()
        return Store(binding['project'], binding['workspace'])

    def mobile_settings(self, profile, values):
        self.mobile_store(profile).save(**values)
        refreshed = None
        if profile.endpoint.is_file():
            try:
                reply = self.connect(profile, safety=True).request({'op': 'refresh-mobile-notifications'}, timeout=2)
                refreshed = reply.get('refreshed') is True
            except Exception:
                refreshed = False
        return {'saved': True, 'host_refreshed': refreshed}

    def mobile_test(self, profile, values):
        from loommode.plugins.mobile_notification.sender import Job, Sender
        store = self.mobile_store(profile)
        settings = store.preferences()
        if values['confirmed'] is not True or values['revision'] != settings.revision or not store.ready(settings):
            raise ValueError('Test requires enabled, confirmed receivers and the current settings')
        with self.mobile_tests:
            if self.mobile_sender is None:
                self.mobile_sender = Sender()
            queued = self.mobile_sender.offer(Job(store, settings, 'test', (uuid4().hex,)))
        if not queued:
            raise ValueError('Notification sender busy')
        return {'queued': True}

    def status(self, profile):
        if not profile.endpoint.exists():
            return {'connection': 'NOT_CONNECTED', 'controls': {'start': profile.can_start() and not profile.used()},
                    'used': profile.used(), 'sessions': [], 'reports': []}
        try:
            # attach_canonical obtained a fresh authenticated status receipt.
            return public_state(self.connect(profile).attach_receipt, profile)
        except WorkflowError:
            # A failed workflow may fence the normal status path. Canonical
            # still has a strictly read-only, authenticated safety projection.
            facts = self.connect(profile, safety=True).attach_receipt
            return {'connection': 'SAFETY_ONLY', 'observed_at': datetime.now(timezone.utc).isoformat(),
                    'run': facts['run_id'], 'node': facts['node'], 'status': 'FAILED' if facts['failed'] else None,
                    'writer': 'HELD' if facts['writer_held'] else None,
                    'attention': '原 Host 已连接。常规状态暂不可取，请根据已证诊断和正式记录处理。',
                    'controls': {'close': facts['writer_held']}, 'sessions': [], 'reports': []}

    def launch(self, profile):
        profile.check_first_use()
        options = ({'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
                   if os.name == 'nt' else {'start_new_session': True})
        process = subprocess.Popen((sys.executable, '-B', str(self.entry), '--binding', profile.binding_pin['path'],
                                    '--op', 'serve'), cwd=self.entry.parents[1], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, **options)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if profile.endpoint.exists():
                return self.connect(profile)
            if process.poll() is not None:
                raise WorkflowError('原 Canonical Host 装配未完成，请用现有 CLI preflight 核对配置。')
            time.sleep(.15)
        raise WorkflowError('尚未取得 Host 端点，请刷新状态确认结果。')

    def operate(self, profile, request):
        action = request.get('action')
        with self.operations:
            if action == 'start':
                if not profile.can_start() or request.get('fingerprint') != profile.preview.get('fingerprint'):
                    raise WorkflowError('请核对当前有效的委托与配置。')
                client = self.connect(profile) if profile.endpoint.exists() else self.launch(profile)
                raw = client.attach_receipt
                if raw['facts'].get('managed_run', {}).get('binding'):
                    return {'receipt': 'ALREADY_CONNECTED', 'run': raw['canonical_entry']['supervisor_run_id']}
                if not public_state(raw, profile)['controls']['start']:
                    raise WorkflowError('当前 Host 状态不允许 START。')
                result = client.request({'op': 'start', 'automatic': True, 'expected_revision': raw['revision'],
                                         **profile.finite})
                return {'receipt': result['status'], 'run': raw['canonical_entry']['supervisor_run_id']}

            if action == 'close':
                client = self.connect(profile, safety=True)
                if request.get('run') != client.attach_receipt['run_id']:
                    raise WorkflowError('原 Run 已变化，请重新核对后操作。')
                result = client.request({'op': 'safe-close'}, timeout=60)
                fields = ('node', 'failed', 'activity_in_flight', 'worker_alive', 'supervisor_alive',
                          'cleanup_proved', 'writer_held', 'workers_joined', 'workers_started')
                return {'receipt': result['status'], 'run': result['run_id'],
                        **{field: result[field] for field in fields}}

            client = self.connect(profile)
            state = public_state(client.attach_receipt, profile)
            if request.get('run') != state['run'] or request.get('revision') != state['revision']:
                raise WorkflowError('显示的 Run 或事实修订已变化，请重新核对。')
            if action == 'pause' and state['controls']['pause']:
                frame = {'text': 'PAUSE ' + self.direction(request), 'expected_revision': state['revision']}
            elif action == 'resume' and state['controls']['resume']:
                frame = {'op': 'resume'}
            elif action == 'gate' and request.get('event') in state['controls']['gate']:
                frame = {'text': request['event'] + ' ' + self.direction(request), 'expected_revision': state['revision']}
            else:
                raise WorkflowError('当前 Host 事实或授权不允许该控制。')
            result = client.request(frame)
            return {'receipt': result['status'], 'run': state['run']}

    @staticmethod
    def direction(request):
        value = request.get('direction')
        if not isinstance(value, str) or not value.strip() or len(value) > 1000:
            raise WorkflowError('请填写明确的操作说明。')
        return value.strip()

    def read_report(self, profile, item):
        client = self.connect(profile)
        selected = reports(client.attach_receipt['facts']).get(item)
        if not selected:
            raise WorkflowError('原件未出现在当前 Host 的已核投影中。')
        raw = client.request({'text': 'ARTIFACT ' + selected['reference']})
        if raw['status'] != 'ARTIFACT' or raw['reference'] != selected['reference']:
            raise WorkflowError('Host 未确认原件。')
        return {**selected, 'content': raw['content'][:120000], 'truncated': len(raw['content']) > 120000}


class ConsoleServer(ThreadingHTTPServer):
    def __init__(self, port, console):
        super().__init__(('127.0.0.1', port), Handler)
        self.console = console
        self.host_header = '127.0.0.1:' + str(self.server_port)
        self.origin = 'http://' + self.host_header
        self.csrf = secrets.token_urlsafe(32)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, body, mime='application/json; charset=utf-8'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except ConnectionError:
            pass  # Observation ended. The Host still owns any accepted operation.

    def admitted(self, *, write=False):
        if self.headers.get_all('Host') != [self.server.host_header]:
            return False
        origin = self.headers.get('Origin')
        site = self.headers.get('Sec-Fetch-Site')
        if origin not in (None, self.server.origin) or site not in (None, 'none', 'same-origin'):
            return False
        if write:
            supplied = self.headers.get('X-LoomMode-Request', '').encode('utf-8')
            return (origin == self.server.origin and self.headers.get('Content-Type') == 'application/json'
                    and hmac.compare_digest(supplied, self.server.csrf.encode('ascii')))
        return True

    def do_GET(self):
        if not self.admitted():
            return self.reply(403, {'error': '本地来源校验失败。'})
        url = urlsplit(self.path)
        if url.netloc or url.scheme:
            return self.reply(404, {'error': '无此入口。'})
        asset = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
                 '/style.css': ('style.css', 'text/css')}.get(url.path)
        if asset and not url.query:
            body = (ASSETS / asset[0]).read_bytes()
            if url.path == '/':
                body = body.replace(b'%%REQUEST_TOKEN%%', self.server.csrf.encode('ascii'))
            return self.reply(200, body, asset[1] + '; charset=utf-8')
        console = self.server.console
        if url.path == '/api/profiles' and not url.query:
            return self.reply(200, [profile.preview for profile in console.profiles.values()])
        args = parse_qs(url.query)
        if url.path == '/api/notifications':
            profile_ids = args.get('profile', [])
            if set(args) != {'profile'} or len(profile_ids) != 1 or profile_ids[0] not in console.profiles:
                return self.reply(404, {'error': '无此本地项目。'})
            try:
                return self.reply(200, console.mobile_store(console.profiles[profile_ids[0]]).view())
            except Exception:
                return self.reply(409, {'error': '手机通知设置暂不可用。'})
        profile = console.profiles.get(args.get('profile', [None])[0])
        if not profile or url.path not in {'/api/status', '/api/report'}:
            return self.reply(404, {'error': '无此本地项目或入口。'})
        try:
            value = (console.status(profile) if url.path == '/api/status'
                     else console.read_report(profile, args.get('id', [''])[0]))
        except (OSError, ValueError):
            return self.reply(409, {'error': '原 Host 或原件暂不可核验。请重新连接或查看正式记录。'})
        return self.reply(200, value)

    def do_POST(self):
        if not self.admitted(write=True):
            return self.reply(403, {'error': '本地操作请求校验失败。'})
        if self.path not in {'/api/control', '/api/notifications/settings', '/api/notifications/test'}:
            return self.reply(404, {'error': '无此入口。'})
        try:
            count = int(self.headers.get('Content-Length', '0'))
            if not 0 < count <= 8192 or self.headers.get('Transfer-Encoding'):
                raise ValueError('invalid request size')
            self.connection.settimeout(5)
            request = _json(self.rfile.read(count))
            if self.path != '/api/control':
                return self.mobile_write(request)
            if not isinstance(request, dict) or set(request) - {'profile', 'action', 'fingerprint', 'run', 'revision', 'event', 'direction'}:
                raise ValueError('invalid request fields')
            if not all(isinstance(field, str) for field in request.values()):
                raise ValueError('invalid request value')
            profile = self.server.console.profiles.get(request.get('profile'))
            if not profile or request.get('action') not in {'start', 'pause', 'resume', 'close', 'gate'}:
                raise ValueError('invalid control')
        except (TypeError, ValueError, OSError):
            return self.reply(400, {'error': '请求格式不正确。'})
        try:
            result = self.server.console.operate(profile, request)
        except (OSError, ValueError):
            return self.reply(409, {'error': '原 Host 拒绝操作或回执暂不可核验。请刷新核对真实状态后再决定。'})
        return self.reply(200, result)

    def mobile_write(self, request):
        settings = self.path == '/api/notifications/settings'
        fields = {'profile', 'confirmed', 'revision'}
        if settings:
            fields.update({'enabled', 'mode', 'events'})
        console = self.server.console
        if (not isinstance(request, dict) or set(request) != fields or not isinstance(request['profile'], str)
                or request['profile'] not in console.profiles):
            return self.reply(400, {'error': '通知请求格式或项目不正确。'})
        profile = console.profiles[request.pop('profile')]
        try:
            result = console.mobile_settings(profile, request) if settings else console.mobile_test(profile, request)
        except Exception:
            return self.reply(409, {'error': '通知操作未接受。请刷新，核对开关、已选通道和本机接收端设置。'})
        return self.reply(200, result)


def main(entry, argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, action='append', required=True,
                        help='Prepared SETUP.json, or an existing canonical-binding.json for observation')
    parser.add_argument('--port', type=int, default=8765, help='Loopback port. Use 0 for automatic selection.')
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args(argv)
    profiles = []
    for index, path in enumerate(args.project):
        try:
            profiles.append(Profile(index, path))
        except (OSError, ValueError, TypeError, KeyError, SyntaxError) as exc:
            print(f'项目 {path.name} 无法载入（{type(exc).__name__}）。请核对原 setup 和 binding。', file=sys.stderr)
    if not profiles:
        parser.error('需要至少一个有效项目配置。')
    try:
        server = ConsoleServer(args.port, Console(entry, profiles))
    except (OSError, OverflowError):
        parser.error('无法监听本地端口。可以使用 --port 0 选择可用端口。')
    with server:
        print(server.origin, flush=True)
        if not args.no_browser:
            webbrowser.open(server.origin)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
    return 0
