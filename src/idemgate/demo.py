"""Run one lost response through four implementations of the charge loop.

    python -m idemgate.demo

Every scenario does the same thing: send one POST /v1/charges, the processor
creates the charge but the response is lost, the client retries with the same
Idempotency-Key. Only the last scenario charges the customer once.
"""

from __future__ import annotations

import io
import json

from .gate import Gate
from .gateway import Gateway, Ledger, LostResponse
from .store import Store

ATTEMPTS = 3


def _read_body(environ) -> bytes:
    size = int(environ.get("CONTENT_LENGTH") or 0)
    stream = environ.get("wsgi.input")
    return stream.read(size) if stream is not None else b""


class ChargeApp:
    """The handler. ``thread_key`` decides whether the processor sees the key."""

    def __init__(self, gateway: Gateway, thread_key: bool = False):
        self.gateway = gateway
        self.thread_key = thread_key
        self.executions = 0

    def __call__(self, environ, start_response):
        self.executions += 1
        body = _read_body(environ)
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return _respond(start_response, 400, {"error": {"type": "invalid_request"}})

        key = environ.get("HTTP_IDEMPOTENCY_KEY") if self.thread_key else None
        try:
            charge = self.gateway.create_charge(
                int(payload.get("amount", 0)),
                currency=payload.get("currency", "usd"),
                customer=payload.get("customer"),
                idempotency_key=key,
            )
        except LostResponse as exc:
            return _respond(
                start_response,
                500,
                {"error": {"type": "processor_error", "message": str(exc)}},
            )
        return _respond(start_response, 200, charge)


def _respond(start_response, code, payload):
    body = json.dumps(payload, sort_keys=True).encode()
    start_response(
        "%d %s" % (code, "OK" if code < 400 else "Error"),
        [("Content-Type", "application/json"), ("Content-Length", str(len(body)))],
    )
    return [body]


def call(app, path, payload, key=None):
    """One HTTP request, in memory."""
    body = json.dumps(payload).encode()
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": path,
        "CONTENT_LENGTH": str(len(body)),
        "CONTENT_TYPE": "application/json",
        "wsgi.input": io.BytesIO(body),
    }
    if key:
        environ["HTTP_IDEMPOTENCY_KEY"] = key
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = dict(headers)
        return None

    out = b"".join(app(environ, start_response))
    return int(captured["status"].split()[0]), json.loads(out or b"{}")


def scenario(name, build_app, key):
    gateway = Gateway(ledger=Ledger(), drop_response_on=(1,))
    store = Store(":memory:")
    app = build_app(gateway, store)
    requests = 0
    status = None
    for _ in range(ATTEMPTS):
        requests += 1
        status, payload = call(
            app, "/v1/charges", {"amount": 4200, "customer": "cus_demo"}, key
        )
        if status < 500:
            break
    store.close()
    return {
        "name": name,
        "requests": requests,
        "charges": gateway.ledger.count(),
        "status": status,
        "replayed": bool(payload.get("replayed")),
        "charge_id": payload.get("id"),
    }


def run_all():
    rows = []

    rows.append(
        scenario(
            "no key at all",
            lambda gw, st: ChargeApp(gw),
            None,
        )
    )
    rows.append(
        scenario(
            "gate, 5xx released",
            lambda gw, st: Gate(ChargeApp(gw), store=st, store_server_errors=False),
            "key-a",
        )
    )
    rows.append(
        scenario(
            "gate, 5xx stored",
            lambda gw, st: Gate(ChargeApp(gw), store=st, store_server_errors=True),
            "key-b",
        )
    )
    rows.append(
        scenario(
            "gate + key threaded to the processor",
            lambda gw, st: Gate(
                ChargeApp(gw, thread_key=True), store=st, store_server_errors=False
            ),
            "key-c",
        )
    )
    return rows


def main():
    rows = run_all()
    width = max(len(r["name"]) for r in rows)
    print("%-*s | %-8s | %-7s | %-6s" % (width, "implementation", "requests", "charges", "status"))
    print("%s-+-%s-+-%s-+-%s" % ("-" * width, "-" * 8, "-" * 7, "-" * 6))
    for row in rows:
        print(
            "%-*s | %-8d | %-7d | %-6d"
            % (width, row["name"], row["requests"], row["charges"], row["status"])
        )
    charged_twice = [r["name"] for r in rows if r["charges"] > 1]
    print()
    print("charged the customer twice: %s" % (", ".join(charged_twice) or "none"))
    return rows


if __name__ == "__main__":
    main()
