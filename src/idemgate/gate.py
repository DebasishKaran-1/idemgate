"""WSGI idempotency gate.

The gate sits in front of a handler and answers three questions for every
request that carries an ``Idempotency-Key`` header:

1. Have I seen this key before, with these same parameters?  -> replay
2. Have I seen this key before, with different parameters?  -> 409 conflict
3. Is another request with this key still running?         -> 409 in flight
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
from typing import Callable, Iterable, Optional

from .store import CONFLICT, IN_FLIGHT, REPLAY, Store

KEY_HEADER = "Idempotency-Key"
MAX_KEY_LENGTH = 255


def fingerprint(method: str, path: str, body: bytes) -> str:
    """Identity of a request: the method, the path and the exact body."""
    digest = hashlib.sha256()
    digest.update(method.encode("latin-1"))
    digest.update(b"\n")
    digest.update(path.encode("latin-1"))
    digest.update(b"\n")
    digest.update(body)
    return digest.hexdigest()


def _json_error(status: str, kind: str, message: str, extra: Optional[dict] = None):
    payload = {"error": {"type": kind, "message": message}}
    if extra:
        payload["error"].update(extra)
    body = json.dumps(payload).encode()
    headers = [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
    return status, headers, body


class Gate:
    """Idempotency as a WSGI middleware.

    Parameters
    ----------
    app:
        The wrapped WSGI application.
    store:
        A :class:`idemgate.store.Store`. One per service, shared across workers.
    ttl:
        How long a finished key is remembered, in seconds. Stripe v1 keeps
        keys for at least 24 hours; that is the default here.
    lease:
        How long a single in-flight attempt may hold a key. Must be longer
        than the handler's worst-case duration, or a slow attempt will be
        mistaken for a dead one and run twice.
    store_server_errors:
        Keep the response of a 5xx so a retry replays it instead of running
        the handler again. Stripe v1 does this; set it to False only if your
        handler is guaranteed side-effect free before the failure point.
    """

    def __init__(
        self,
        app: Callable,
        store: Store,
        ttl: float = 86400.0,
        lease: float = 30.0,
        store_server_errors: bool = True,
        require_key_for: Iterable[str] = ("POST",),
        max_key_length: int = MAX_KEY_LENGTH,
    ):
        self.app = app
        self.store = store
        self.ttl = ttl
        self.lease = lease
        self.store_server_errors = store_server_errors
        self.require_key_for = tuple(require_key_for)
        self.max_key_length = max_key_length

    # -- WSGI ----------------------------------------------------------
    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")
        body = _read_body(environ)
        key = (environ.get("HTTP_IDEMPOTENCY_KEY") or "").strip()

        if not key:
            if method in self.require_key_for:
                status, headers, payload = _json_error(
                    "400 Bad Request",
                    "idempotency_error",
                    "Missing Idempotency-Key header on a %s request." % method,
                )
                start_response(status, headers)
                return [payload]
            return self._passthrough(environ, start_response, body)

        if len(key) > self.max_key_length:
            status, headers, payload = _json_error(
                "400 Bad Request",
                "idempotency_error",
                "Idempotency-Key must be at most %d characters." % self.max_key_length,
            )
            start_response(status, headers)
            return [payload]

        decision = self.store.begin(
            key, fingerprint(method, path, body), ttl=self.ttl, lease=self.lease
        )

        if decision.verdict == REPLAY:
            record = decision.record
            headers = [
                ("Content-Type", "application/json"),
                ("Idempotency-Key", key),
                ("Idempotent-Replayed", "true"),
            ]
            payload = (record.response_body or "").encode()
            headers.append(("Content-Length", str(len(payload))))
            start_response("%d Replayed" % (record.response_code or 200), headers)
            return [payload]

        if decision.verdict == CONFLICT:
            status, headers, payload = _json_error(
                "409 Conflict",
                "idempotency_error",
                "Keys for idempotent requests can only be used with the same "
                "parameters they were first used with.",
            )
            headers.append(("Idempotency-Key", key))
            start_response(status, headers)
            return [payload]

        if decision.verdict == IN_FLIGHT:
            status, headers, payload = _json_error(
                "409 Conflict",
                "idempotency_error",
                "A request with this Idempotency-Key is already in progress. "
                "Retry after the interval in the Retry-After header.",
            )
            headers.append(("Idempotency-Key", key))
            headers.append(("Retry-After", str(decision.retry_after or 1)))
            start_response(status, headers)
            return [payload]

        # verdict == execute
        captured = {}

        def capture(status, headers, exc_info=None):
            captured["status"] = status
            captured["headers"] = headers
            return None

        try:
            payload = b"".join(self.app(environ, capture))
        except Exception:  # the handler died: the key must not stay reserved
            self.store.release(key, decision.owner)
            print("idemgate: handler raised, key released", file=sys.stderr)
            raise

        status_line = captured.get("status", "500 Internal Server Error")
        code = int(status_line.split()[0])
        keep = code < 500 or self.store_server_errors
        if keep:
            self.store.finish(
                key, decision.owner, code, payload.decode("utf-8", "replace"), ttl=self.ttl
            )
        else:
            self.store.release(key, decision.owner)

        headers = list(captured.get("headers", []))
        headers.append(("Idempotency-Key", key))
        headers.append(("Idempotent-Replayed", "false"))
        start_response(status_line, headers)
        return [payload]

    # -- helpers -------------------------------------------------------
    def _passthrough(self, environ, start_response, body):
        environ["wsgi.input"] = io.BytesIO(body)
        return self.app(environ, start_response)


def _read_body(environ) -> bytes:
    """Drain the request body once, so it can be hashed and replayed."""
    length = environ.get("CONTENT_LENGTH") or ""
    try:
        size = int(length)
    except ValueError:
        size = 0
    stream = environ.get("wsgi.input")
    if stream is None:
        return b""
    if size:
        body = stream.read(size)
    else:
        body = stream.read()
    environ["wsgi.input"] = io.BytesIO(body)
    return body or b""
