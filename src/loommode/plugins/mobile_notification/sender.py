"""Bounded best-effort sender. The workflow never waits for this daemon."""
from collections import deque
from dataclasses import dataclass
from threading import Condition, Thread
from time import monotonic

from .settings import EVENTS, RESULTS, Preferences, Store
from .transport import MODES, Notification, publish, sanitize


@dataclass(frozen=True)
class Job:
    store: Store
    preferences: Preferences
    kind: str
    identity: tuple[str, ...]


class Sender:
    def __init__(self, *, capacity=24):
        self._capacity = capacity
        self._pending = deque()
        self._seen = {}
        self._rate = deque()
        self._condition = Condition()
        self._closed = False
        self._thread = Thread(target=self._run, name="loommode-mobile-sender", daemon=True)
        self._thread.start()

    def offer(self, job):
        if not job.preferences.enabled or (job.kind != "test" and job.kind not in job.preferences.events):
            return False
        if not self._condition.acquire(blocking=False):
            return False
        try:
            if self._closed or not self._thread.is_alive() or job.identity in self._seen:
                return False
            # Remember dropped events too, so repeated snapshots cannot replay them.
            self._seen[job.identity] = None
            if len(self._seen) > 512:
                del self._seen[next(iter(self._seen))]
            if len(self._pending) >= self._capacity:
                return False
            self._pending.append(job)
            self._condition.notify()
            return True
        finally:
            self._condition.release()

    def close(self):
        with self._condition:
            self._closed = True
            self._pending.clear()
            self._condition.notify()

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending or self._closed)
                if self._closed:
                    return
                job = self._pending.popleft()
            try:
                self._send(job)
            except Exception:
                self._record(job, "FAILED", ())

    @staticmethod
    def _record(job, status, attempts):
        try:
            job.store.result(job.kind, status, attempts)
        except Exception:
            pass  # Auxiliary status storage never changes delivery or workflow decisions.

    def _send(self, job):
        previous = job.preferences
        notification = Notification("LoomMode", sanitize(EVENTS[job.kind], 160))
        attempts = []
        for provider in MODES[previous.mode]:
            now = monotonic()
            while self._rate and now - self._rate[0] >= 60:
                self._rate.popleft()
            if len(self._rate) >= 36:
                attempts.append((provider, "RATE_LIMITED"))
                break
            self._record(job, "SENDING", attempts)
            try:
                same_settings = not self._closed and job.store.preferences() == previous
                target, receivers = job.store.receivers(previous.mode) if same_settings else ("", {})
            except (OSError, ValueError):
                target, receivers = "", {}
            if target != previous.target:
                self._record(job, "CANCELED", attempts)
                return
            self._rate.append(now)
            try:
                result = publish(provider, notification, receivers[provider])
                if result not in RESULTS:
                    result = "SENDER_ERROR"
            except Exception:
                result = "SENDER_ERROR"
            attempts.append((provider, result))
            if previous.mode == "fallback" and result == "ACCEPTED":
                break
        status = "ACCEPTED" if any(result == "ACCEPTED" for _, result in attempts) else "FAILED"
        self._record(job, status, attempts)
