"""Project-scoped local preferences and separate receiver storage."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from time import sleep, time
from uuid import uuid4

from loommode.host.ownership import _check_namespace, _known_local_appdata, workspace_identity

from .transport import MODES


EVENTS = {
    "task_completed": "一项任务已验收，检查点已核实。",
    "stage_completed": "一个阶段已完成正式验收和收束记录。",
    "owner_decision": "有正式事项等待 Owner 决定。请查看本地控制台。",
    "blocked": "工作流已进入明确阻断。请查看本地控制台。",
    "delegation_completed": "本次授权范围已完成。请查看本地正式记录。",
    "test": "这是一条由本地控制台主动发起的 LoomMode 测试通知。",
}
DEFAULT_EVENTS = tuple(kind for kind in EVENTS if kind not in {"task_completed", "test"})
RESULTS = frozenset({"ACCEPTED", "TLS_ERROR", "TIMEOUT", "NETWORK_ERROR", "RESPONSE_INVALID",
                     "RATE_LIMITED", "REDIRECT_REFUSED", "HTTP_ERROR", "SEND_FAILED", "INVALID_RECEIVER",
                     "DAILY_LIMIT", "PROVIDER_REJECTED", "SENDER_ERROR"})
_IDENTITY = re.compile(r"[0-9a-f]{32}")
_RECEIVERS = {"ntfy": re.compile(r"[A-Za-z0-9_-]{38,64}"),
              "bark": re.compile(r"[A-Za-z0-9_-]{16,256}")}


@dataclass(frozen=True)
class Preferences:
    enabled: bool = False
    mode: str = "ntfy"
    events: tuple[str, ...] = DEFAULT_EVENTS
    revision: str = "0"
    target: str = ""


def _base():
    base = _known_local_appdata() if os.name == "nt" else Path.home() / ".local" / "state"
    # The public provider requires a new explicit receiver selection.
    return base / "LoomMode" / "public-mobile-notifications"


def _read(path):
    _check_namespace(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 8192:
        raise ValueError("Invalid notification setting file")
    if os.name != "nt" and path.name == "receivers.json" and info.st_mode & 0o077:
        raise ValueError("Invalid receiver file permissions")
    with path.open("rb") as stream:
        value = json.loads(stream.read(8193))
    if not isinstance(value, dict):
        raise ValueError("Invalid notification setting format")
    return value


def _write(path, value):
    _check_namespace(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name("." + uuid4().hex + ".tmp")
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
        for attempt in range(3):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                sleep(.025)  # Windows readers can briefly deny delete-sharing.
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _settings_write(directory):
    path = directory / "edit.lock"
    _check_namespace(path)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as lock:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield  # Closing the descriptor releases the OS lock, including after a crash.


def _valid_receiver(provider, value):
    return (isinstance(value, str) and _RECEIVERS[provider].fullmatch(value)
            and not any(mark in value.lower() for mark in ("placeholder", "replace", "your_token", "your-token")))


def _valid_selection(enabled, mode, events):
    if (type(enabled) is not bool or not isinstance(mode, str) or mode not in MODES
            or not isinstance(events, list) or len(events) > len(EVENTS) - 1
            or any(not isinstance(kind, str) or kind not in EVENTS or kind == "test" for kind in events)
            or len(events) != len(set(events))):
        raise ValueError("Invalid notification selection")


class Store:
    def __init__(self, project, workspace):
        identity = json.dumps([project, workspace_identity(workspace)], ensure_ascii=False)
        self.directory = _base() / sha256(identity.encode("utf-8")).hexdigest()

    def preferences(self):
        data = _read(self.directory / "preferences.json")
        if not data:
            return Preferences()
        if set(data) != {"enabled", "mode", "events", "revision", "target"}:
            raise ValueError("Invalid notification settings")
        _valid_selection(data["enabled"], data["mode"], data["events"])
        if (not isinstance(data["revision"], str) or not _IDENTITY.fullmatch(data["revision"])
                or not isinstance(data["target"], str)
                or (data["enabled"] and not _IDENTITY.fullmatch(data["target"]))):
            raise ValueError("Invalid notification revision")
        return Preferences(data["enabled"], data["mode"], tuple(data["events"]), data["revision"], data["target"])

    def receivers(self, mode):
        data = _read(self.directory / "receivers.json")
        generation = data.get("generation", "")
        values = {provider: data.get(provider) for provider in MODES[mode]}
        if (not isinstance(generation, str) or not _IDENTITY.fullmatch(generation)
                or not all(_valid_receiver(provider, value) for provider, value in values.items())):
            raise ValueError("Selected receivers are not configured")
        pin = json.dumps([generation, values], sort_keys=True)
        return sha256(pin.encode("utf-8")).hexdigest()[:32], values

    def configure_receivers(self, mode, receivers):
        if set(receivers) != set(MODES[mode]) or not all(_valid_receiver(key, value) for key, value in receivers.items()):
            raise ValueError("Invalid receiver")
        with _settings_write(self.directory):
            _write(self.directory / "receivers.json", {"generation": uuid4().hex, **receivers})

    def save(self, *, enabled, mode, events, revision, confirmed):
        _valid_selection(enabled, mode, events)
        if type(confirmed) is not bool or (enabled and not confirmed) or not isinstance(revision, str):
            raise ValueError("Notification configuration needs confirmation")
        with _settings_write(self.directory):
            if revision != self.preferences().revision:
                raise ValueError("Notification settings changed")
            target = self.receivers(mode)[0] if enabled else ""
            _write(self.directory / "preferences.json", {"enabled": enabled, "mode": mode, "events": events,
                   "revision": uuid4().hex, "target": target})

    def ready(self, preferences):
        if not preferences.enabled:
            return False
        try:
            return self.receivers(preferences.mode)[0] == preferences.target
        except (OSError, ValueError):
            return False

    def result(self, kind, status, attempts):
        _write(self.directory / "recent.json", {"event": kind, "status": status,
               "attempts": [{"provider": provider, "result": result} for provider, result in attempts],
               "time": time()})

    def view(self):
        preferences = self.preferences()
        value = _read(self.directory / "recent.json")
        recent = None
        # Only explicitly allowed fields and vocabulary go back to the browser.
        if (isinstance(value.get("event"), str) and value["event"] in EVENTS
                and value.get("status") in ("SENDING", "ACCEPTED", "FAILED", "CANCELED")
                and type(value.get("time")) in (int, float) and 0 < value["time"] <= time() + 60
                and isinstance(value.get("attempts"), list)):
            status = value["status"]
            if status == "SENDING" and time() - value["time"] > 25:
                status = "UNCONFIRMED"
            attempts = [{"provider": row["provider"], "result": row["result"]} for row in value["attempts"][:2]
                        if isinstance(row, dict) and row.get("provider") in ("bark", "ntfy")
                        and isinstance(row.get("result"), str) and row["result"] in RESULTS]
            recent = {"event": value["event"], "status": status, "attempts": attempts, "time": value["time"]}
        return {"enabled": preferences.enabled, "mode": preferences.mode, "events": preferences.events,
                "revision": preferences.revision, "ready": self.ready(preferences), "recent": recent}
