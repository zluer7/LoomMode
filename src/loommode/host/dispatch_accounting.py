"""Append-only dispatch receipts shared by managed callers."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from .bootstrap import _output_path
from loommode.workflow.errors import WorkflowError


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def publish(path, value):
    path = Path(path)
    _output_path(path.parent, path)
    raw = (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()
    with path.open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}


class DispatchAccounting:
    _event_count = 0
    _head = None

    def events(self):
        _output_path(self.directory.parent, self.directory)
        rows = []
        previous = None
        names = sorted(self.directory.glob('event-*.json'))
        for ordinal, path in enumerate(names, 1):
            if path.name != 'event-%06d.json' % ordinal:
                raise WorkflowError('caller accounting sequence missing/conflicting; no replay')
            _output_path(self.directory, path)
            raw = path.read_bytes()
            value = json.loads(raw)
            if value.get('previous') != previous or value.get('sequence') != ordinal:
                raise WorkflowError('caller accounting chain changed; no replay')
            rows.append(value)
            previous = hashlib.sha256(raw).hexdigest()
        if len(rows) != self._event_count or previous != self._head:
            raise WorkflowError('caller accounting head removed/changed; no replay')
        return rows

    def append(self, kind, reservation_id, **fields):
        rows = self.events()
        value = {'sequence': len(rows) + 1, 'previous': self._head, 'kind': kind,
                 'reservation_id': reservation_id, 'at_utc': datetime.now(timezone.utc).isoformat(), **fields}
        pin = publish(self.directory / ('event-%06d.json' % (len(rows) + 1)), value)
        self._event_count += 1
        self._head = pin['sha256']
        return pin
