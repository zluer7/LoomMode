import json
from http.client import HTTPConnection
from io import BytesIO, StringIO
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loommode.host.web_console import Console, ConsoleServer, public_state, reports
from loommode.host.canonical import CanonicalHost
from loommode.workflow.errors import WorkflowError


class ConsoleHTTPTests(unittest.TestCase):
    def setUp(self):
        self.ops = []
        self.profile = SimpleNamespace(id='1', preview={'id': '1', 'project': 'Fixture'})
        console = SimpleNamespace(profiles={'1': self.profile}, status=lambda _: {'connection': 'NOT_CONNECTED'},
                                  operate=lambda _profile, frame: self.ops.append(frame) or {'receipt': 'FIXTURE'})
        self.server = ConsoleServer(0, console)
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, headers=None, body=None):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            result = conn.getresponse()
            return result.status, result.headers, result.read()
        finally:
            conn.close()

    def test_start_page_serves_local_assets_without_dispatch(self):
        status, headers, body = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn(b'loommode-request', body)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertEqual(self.request('GET', '/api/status?profile=1')[0], 200)
        self.assertEqual(self.request('GET', '/api/control')[0], 404)
        self.assertEqual(self.request('GET', '/%2e%2e/pyproject.toml')[0], 404)
        self.assertEqual(self.ops, [])

    def test_control_requires_expected_host_origin_and_csrf(self):
        body = json.dumps({'profile': '1', 'action': 'close'})
        good = {'Origin': self.server.origin, 'Content-Type': 'application/json', 'X-LoomMode-Request': self.server.csrf}
        for bad in ({'Host': 'localhost'}, {'Origin': 'https://example.test'}, {'Origin': 'null'},
                    {'X-LoomMode-Request': 'wrong'}, {'Sec-Fetch-Site': 'cross-site'}):
            with self.subTest(bad=bad):
                self.assertEqual(self.request('POST', '/api/control', good | bad, body)[0], 403)
        self.assertEqual(self.ops, [])
        self.assertEqual(self.request('POST', '/api/control', good, body)[0], 200)
        self.assertEqual(len(self.ops), 1)

    def test_dangerous_or_unregistered_targets_are_refused(self):
        headers = {'Origin': self.server.origin, 'Content-Type': 'application/json', 'X-LoomMode-Request': self.server.csrf}
        for frame in ({'profile': '1', 'action': 'start', 'path': 'anything'}, {'profile': '2', 'action': 'start'},
                      {'profile': '1', 'action': 'shell'}, {'profile': '1', 'action': ['start']}):
            self.assertEqual(self.request('POST', '/api/control', headers, json.dumps(frame))[0], 400)
        self.assertEqual(self.ops, [])


class ConsoleRouteTests(unittest.TestCase):
    def setUp(self):
        self.profile = SimpleNamespace(id='1', preview={'fingerprint': 'pinned'}, can_start=lambda: True,
                                       endpoint=SimpleNamespace(exists=lambda: True),
                                       binding={'grants': {'allow_owner_events': True}},
                                       finite={'scope': 'explicit_bounded_scope', 'scope_id': 'FX',
                                               'authority_ref': 'parent', 'authority_sha256': '0' * 64})
        self.console = Console(Path('tools/loommode.py'), [self.profile])
        self.raw = {'revision': 'actual', 'canonical_entry': {'supervisor_run_id': 'run-one', 'lease_status': 'HELD'},
                    'facts': {'availability': 'AVAILABLE', 'node': 'STAGE_START', 'managed_run': {'binding': None}}}
        self.frames = []
        self.client = SimpleNamespace(attach_receipt=self.raw,
                                      request=lambda frame, **_opts: self.frames.append(frame) or {'status': 'MANAGED_STARTED'})

    def test_start_uses_pinned_scope_and_existing_start_is_observation(self):
        request = {'action': 'start', 'fingerprint': 'pinned'}
        with patch.object(self.console, 'connect', return_value=self.client):
            self.assertEqual(self.console.operate(self.profile, request)['receipt'], 'MANAGED_STARTED')
            self.raw['facts']['managed_run']['binding'] = {'scope': 'explicit_bounded_scope'}
            self.assertEqual(self.console.operate(self.profile, request)['receipt'], 'ALREADY_CONNECTED')
        self.assertEqual(self.frames, [{'op': 'start', 'automatic': True, 'expected_revision': 'actual',
                                        **self.profile.finite}])

    def test_pause_rejects_stale_status_and_preserves_current_host_direction(self):
        self.raw['facts'].update(node='EXECUTOR_IMPLEMENT', managed_run={'binding': {'scope': 'stage'}, 'accepting_events': True})
        request = {'action': 'pause', 'run': 'run-one', 'revision': 'stale', 'direction': 'Observe approved stop'}
        with patch.object(self.console, 'connect', return_value=self.client):
            with self.assertRaises(WorkflowError):
                self.console.operate(self.profile, request)
            self.console.operate(self.profile, {**request, 'revision': 'actual'})
        self.assertEqual(self.frames, [{'text': 'PAUSE Observe approved stop', 'expected_revision': 'actual'}])

    def test_projection_does_not_expose_raw_run_frames_and_report_path_is_not_supplied(self):
        self.raw['credential'] = 'do-not-export'
        fact = self.raw['facts']
        fact['activity'] = {'last_result': {'invocation': {'raw_output': 'do-not-export'}}}
        selected = 'report.md#sha256=' + 'a' * 64
        fact['task'] = {'formal_refs': {'EXECUTION_REPORT': {'verification': 'VERIFIED', 'reference': selected},
                                        'DRAFT': {'verification': 'UNVERIFIED', 'reference': 'other'}}}
        payload = public_state(self.raw, self.profile)
        self.assertNotIn('do-not-export', json.dumps(payload))
        self.assertEqual(list(reports(fact)), ['a' * 64])
        with patch.object(self.console, 'connect', return_value=self.client), self.assertRaises(WorkflowError):
            self.console.read_report(self.profile, '../../auth.json')
        self.assertEqual(self.frames, [])

    def test_disconnected_observer_cannot_end_canonical_listener(self):
        class ClosedReply(BytesIO):
            def __exit__(self, *_error):
                raise BrokenPipeError('observer left while response was flushing')

        class Connection:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *_error):
                pass

            def settimeout(self, _seconds):
                pass

            def makefile(self, _mode):
                return self.stream

        served = []
        stop = Event()
        host = CanonicalHost.__new__(CanonicalHost)
        host._stop, host._closed = stop, Event()
        host.binding = {'project': 'FX'}
        host.metadata = {'token': 'private-test-token'}
        host.supervisor = SimpleNamespace(run_id='run-one')
        frame = {'token': host.metadata['token'], 'binding': host.binding, 'run_id': 'run-one',
                 'nonce': 'a' * 32, 'frame': {'op': 'status'}}
        raw = json.dumps(frame).encode() + b'\n'
        peers = iter((Connection(ClosedReply(raw)), Connection(BytesIO(raw))))
        host._listener = SimpleNamespace(accept=lambda: (next(peers), None), close=lambda: None)
        host._finish = lambda: served.append('finish')

        def status(owner_frame):
            served.append(owner_frame['op'])
            if len(served) == 2:
                stop.set()
            return {'status': 'FACTS'}

        host.request = status
        with patch('sys.stderr', StringIO()) as stderr:
            host._serve()
        self.assertEqual(served, ['status', 'status', 'finish'])
        self.assertIn('BrokenPipeError', stderr.getvalue())

    def test_failed_host_still_has_authenticated_safety_view_and_close(self):
        safety = SimpleNamespace(attach_receipt={'run_id': 'run-one', 'node': 'FAILED', 'writer_held': True,
                                                'failed': True})
        with patch.object(self.console, 'connect', side_effect=[WorkflowError('unknown effects'), safety]) as connect:
            status = self.console.status(self.profile)
        self.assertEqual(status['connection'], 'SAFETY_ONLY')
        self.assertEqual(status['run'], 'run-one')
        self.assertEqual(status['controls'], {'close': True})
        self.assertTrue(connect.call_args.kwargs['safety'])
