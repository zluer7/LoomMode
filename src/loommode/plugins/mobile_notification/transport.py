"""Standard-library client for the documented public ntfy and Bark APIs."""
from dataclasses import dataclass
import http.client
import json
import ssl
from time import monotonic


MODES = {"ntfy": ("ntfy",), "bark": ("bark",),
         "fallback": ("bark", "ntfy"), "dual": ("ntfy", "bark")}
_ENDPOINTS = {"ntfy": ("ntfy.sh", "/"), "bark": ("api.day.app", "/push")}
_TIMEOUT = 4
_RESPONSE_LIMIT = 64 * 1024


@dataclass(frozen=True)
class Notification:
    title: str
    message: str
    priority: int = 3
    tags: tuple[str, ...] = ()


def sanitize(value: str, limit: int) -> str:
    printable = "".join(character if character.isprintable() else " " for character in value)
    return " ".join(printable.split())[:limit]


def _bark_reply(response, deadline):
    chunks = bytearray()
    while monotonic() < deadline:
        chunk = response.read1(min(4096, _RESPONSE_LIMIT + 1 - len(chunks)))
        if not chunk:
            message = json.loads(chunks)
            if not isinstance(message, dict) or type(message.get("code")) is not int:
                return "RESPONSE_INVALID"
            return "ACCEPTED" if message["code"] == 200 else "PROVIDER_REJECTED"
        chunks.extend(chunk)
        if len(chunks) > _RESPONSE_LIMIT:
            return "RESPONSE_INVALID"
    return "TIMEOUT"


def publish(provider, notification, receiver, *, connection=http.client.HTTPSConnection):
    host, route = _ENDPOINTS[provider]
    headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "LoomMode/2.1.0"}
    if provider == "ntfy":
        body = {"topic": receiver, "title": notification.title, "message": notification.message,
                "priority": notification.priority, "tags": notification.tags}
        headers["Cache"] = "no"
    else:
        body = {"device_key": receiver, "title": notification.title, "body": notification.message}
    client = connection(host, timeout=_TIMEOUT, context=ssl.create_default_context())
    deadline = monotonic() + _TIMEOUT
    try:
        client.request("POST", route, json.dumps(body, ensure_ascii=False).encode("utf-8"), headers)
        with client.getresponse() as response:
            if response.status == 429:
                return "RATE_LIMITED"
            if 300 <= response.status < 400:
                return "REDIRECT_REFUSED"
            if not 200 <= response.status < 300:
                return "HTTP_ERROR"
            return _bark_reply(response, deadline) if provider == "bark" else "ACCEPTED"
    except TimeoutError:
        return "TIMEOUT"
    except ssl.SSLError:
        return "TLS_ERROR"
    except (OSError, http.client.HTTPException):
        return "NETWORK_ERROR"
    except (ValueError, RecursionError):
        return "RESPONSE_INVALID"
    finally:
        client.close()
