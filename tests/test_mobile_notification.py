import io
import json
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from loommode.plugins.mobile_notification import sender, settings, transport


class Response(io.BytesIO):
    def __init__(self, body=b'', status=200):
        super().__init__(body)
        self.status = status


class TransportTests(unittest.TestCase):
    notification = transport.Notification('LoomMode', 'fixed')

    def connect(self, response):
        client = Mock()
        client.getresponse.return_value = response
        return Mock(return_value=client), client

    def test_ntfy_request_is_fixed_https_with_verified_tls_no_cache(self):
        connect, client = self.connect(Response(status=204))
        self.assertEqual(transport.publish('ntfy', self.notification, 'synthetic', connection=connect), 'ACCEPTED')
        self.assertEqual(connect.call_args.args, ('ntfy.sh',))
        context = connect.call_args.kwargs['context']
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        method, path, body, headers = client.request.call_args.args
        self.assertEqual((method, path, headers['Cache']), ('POST', '/', 'no'))
        self.assertEqual(json.loads(body), {'topic':'synthetic', 'title':'LoomMode',
                                           'message':'fixed', 'priority':3, 'tags':[]})
        client.close.assert_called_once()

    def test_bark_public_request_and_response(self):
        for body, status, outcome in [(b'{"code":200}', 200, 'ACCEPTED'),
                (b'{"code":400}', 200, 'PROVIDER_REJECTED'),
                (b'{"code":"secret"}', 200, 'RESPONSE_INVALID'),
                (b'[]', 200, 'RESPONSE_INVALID'), (b' ' * 65_537, 200, 'RESPONSE_INVALID'),
                (b'', 307, 'REDIRECT_REFUSED'), (b'', 429, 'RATE_LIMITED'), (b'', 503, 'HTTP_ERROR')]:
            with self.subTest(status=status, outcome=outcome):
                connect, client = self.connect(Response(body, status))
                self.assertEqual(transport.publish('bark',self.notification,'synthetic',connection=connect),outcome)
                self.assertEqual(connect.call_args.args, ('api.day.app',))
                method, path, payload, _ = client.request.call_args.args
                self.assertEqual((method,path),('POST','/push'))
                self.assertEqual(json.loads(payload),{'device_key':'synthetic','title':'LoomMode','body':'fixed'})
                client.request.assert_called_once()

    def test_failure_classification_has_no_private_details(self):
        for error, outcome in [(TimeoutError('secret'),'TIMEOUT'),
                               (ssl.SSLError('secret'),'TLS_ERROR'), (OSError('secret'),'NETWORK_ERROR')]:
            connect, client = self.connect(Response())
            client.request.side_effect = error
            self.assertEqual(transport.publish('ntfy',self.notification,'synthetic',connection=connect),outcome)
            client.close.assert_called_once()


class LocalSettingsTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.base = Path(root.name)
        self.workspace = self.base / 'work'
        self.workspace.mkdir()
        mock = patch.object(settings, '_base', return_value=self.base / 'private')
        mock.start()
        self.addCleanup(mock.stop)
        self.store = settings.Store('FX', self.workspace)

    def save(self, mode='bark', *, enabled=True, events=None):
        self.store.save(enabled=enabled, mode=mode, events=events or ['stage_completed'],
                        revision=self.store.preferences().revision, confirmed=enabled)
        return self.store.preferences()

    def test_off_no_credential_reads_and_project_isolation(self):
        with patch.object(settings.Store, 'receivers', side_effect=AssertionError):
            public = self.store.view()
            self.assertFalse(public['enabled'])
            self.assertFalse(public['ready'])
            self.assertNotIn('task_completed', public['events'])
            self.assertEqual(public['revision'], '0')
            self.assertFalse(self.store.directory.exists())
        self.store.configure_receivers('bark', {'bark': 'offline-fixture-Bark-123'})
        revision = self.save()
        self.assertTrue(self.store.view()['ready'])
        self.assertNotIn('offline-fixture', json.dumps(self.store.view()))
        self.assertNotIn(revision.target, json.dumps(self.store.view()))
        self.assertFalse(settings.Store('OTHER', self.workspace).view()['enabled'])
        with self.assertRaises(ValueError):
            self.store.save(enabled=False, mode='bark', events=[], revision='0', confirmed=False)

    def test_selected_credentials_and_new_target_needs_confirmation(self):
        self.store.configure_receivers('bark', {'bark': 'offline-fixture-Bark-123'})
        with self.assertRaises(ValueError):
            self.save('fallback')
        with self.assertRaises(ValueError):
            self.store.save(enabled=True, mode='bark', events=[], revision='0', confirmed=False)
        original = self.save()
        receiver_file = self.store.directory / 'receivers.json'
        document = json.loads(receiver_file.read_bytes())
        document['bark'] = 'other-fixture-Bark-123'
        receiver_file.write_text(json.dumps(document), encoding='utf-8')
        self.assertFalse(self.store.view()['ready'])
        self.assertNotEqual(original.target, self.save().target)
        with self.assertRaises(ValueError):
            self.store.configure_receivers('ntfy', {'ntfy': 'https://example.invalid/token'})
        self.save(enabled=False)
        self.assertFalse(self.store.view()['ready'])

    def start_sender(self, capacity=24):
        worker = sender.Sender(capacity=capacity)
        self.addCleanup(worker.close)
        return worker

    @staticmethod
    def wait_for(predicate, timeout=4):
        end = monotonic() + timeout
        while monotonic() < end:
            if predicate():
                return True
            sleep(.015)
        return False

    def submit(self, worker, prefs, identity, kind='stage_completed'):
        self.assertTrue(worker.offer(sender.Job(self.store, prefs, kind, (identity,))))

    def test_modes_keep_explicit_order_and_never_retry(self):
        self.store.configure_receivers('dual', {'bark': 'offline-fixture-Bark-123', 'ntfy': 't' * 42})
        worker = self.start_sender()
        sequences = [('fallback', ['ACCEPTED'], ['bark']),
                     ('fallback', ['TIMEOUT', 'ACCEPTED'], ['bark', 'ntfy']),
                     ('dual', ['ACCEPTED', 'RATE_LIMITED'], ['ntfy', 'bark']),
                     ('ntfy', ['TIMEOUT'], ['ntfy'])]
        for i, (mode, results, providers) in enumerate(sequences):
            prefs = self.save(mode)
            with patch.object(sender, 'publish', side_effect=results) as deliver, patch.object(self.store, 'result') as record:
                kind = 'stage_completed'
                self.submit(worker, prefs, str(i), kind)
                final = 'ACCEPTED' if 'ACCEPTED' in results else 'FAILED'
                self.assertTrue(self.wait_for(lambda: record.call_args == unittest.mock.call(kind, final, list(zip(providers, results)))))
                self.assertEqual([call.args[0] for call in deliver.call_args_list], providers)
                self.assertFalse(worker.offer(sender.Job(self.store, prefs, kind, (str(i),))))
                self.assertFalse(worker.offer(sender.Job(self.store, prefs, 'task_completed', ('filtered',))))

    def test_full_queue_close_and_private_target_change_drop_old_events(self):
        self.store.configure_receivers('bark', {'bark': 'offline-fixture-Bark-123'})
        prefs = self.save()
        worker = self.start_sender(capacity=1)
        entered = Event()
        release = Event()
        self.addCleanup(release.set)

        def slow(*_):
            entered.set()
            release.wait(8)
            return 'ACCEPTED'

        with patch.object(sender, 'publish', side_effect=slow) as deliver:
            self.submit(worker, prefs, 'in-flight')
            self.assertTrue(entered.wait(2))
            self.submit(worker, prefs, 'queued')
            start = monotonic()
            self.assertFalse(worker.offer(sender.Job(self.store, prefs, 'stage_completed', ('overflow',))))
            self.assertLess(monotonic() - start, .2)
            self.store.configure_receivers('bark', {'bark': 'different-fixture-Bark-123'})
            self.save()
            release.set()
            self.assertTrue(self.wait_for(lambda: (self.store.view()['recent'] or {}).get('status') == 'CANCELED'))
            deliver.assert_called_once()
            worker.close()
            self.assertFalse(worker.offer(sender.Job(self.store, prefs, 'stage_completed', ('closed',))))

    def test_worker_survives_sender_and_result_storage_exceptions(self):
        self.store.configure_receivers('bark', {'bark': 'offline-fixture-Bark-123'})
        prefs = self.save()
        worker = self.start_sender()
        with patch.object(sender, 'publish', side_effect=[RuntimeError('private-data'), 'ACCEPTED']) as deliver:
            with patch.object(self.store, 'result', side_effect=PermissionError):
                self.submit(worker, prefs, 'failed')
                self.assertTrue(self.wait_for(lambda: deliver.call_count == 1))
            self.submit(worker, prefs, 'next')
            self.assertTrue(self.wait_for(lambda: (self.store.view()['recent'] or {}).get('status') == 'ACCEPTED'))
            self.assertNotIn('private-data', json.dumps(self.store.view()))
