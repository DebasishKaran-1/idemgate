import io
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from idemgate.demo import ChargeApp, call
from idemgate.gate import Gate, fingerprint
from idemgate.gateway import Gateway
from idemgate.store import Store


def echo_app(environ, start_response):
    body = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
    out = json.dumps({"seen": body.decode()}).encode()
    start_response("200 OK", [("Content-Type", "application/json"),
                              ("Content-Length", str(len(out)))])
    return [out]


class GateTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")

    def tearDown(self):
        self.store.close()

    def test_missing_key_is_rejected(self):
        gate = Gate(echo_app, store=self.store)
        status, payload = call(gate, "/v1/charges", {"amount": 1})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["type"], "idempotency_error")

    def test_short_key_is_rejected(self):
        gate = Gate(echo_app, store=self.store, max_key_length=4)
        status, _ = call(gate, "/v1/charges", {"amount": 1}, key="toolong")
        self.assertEqual(status, 400)

    def test_same_request_replays_the_stored_response(self):
        gate = Gate(echo_app, store=self.store)
        first, body_one = call(gate, "/v1/charges", {"amount": 1}, key="k1")
        second, body_two = call(gate, "/v1/charges", {"amount": 1}, key="k1")
        self.assertEqual(first, 200)
        self.assertEqual(second, 200)
        self.assertEqual(body_one, body_two)

    def test_different_body_conflicts(self):
        gate = Gate(echo_app, store=self.store)
        call(gate, "/v1/charges", {"amount": 1}, key="k1")
        status, payload = call(gate, "/v1/charges", {"amount": 2}, key="k1")
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["type"], "idempotency_error")

    def test_handle_ran_once_under_concurrency(self):
        runs = {"n": 0}
        runs_lock = threading.Lock()
        results = []
        everyone_else_done = threading.Event()

        def slow_app(environ, start_response):
            # Hold the winning request until every other caller has its answer,
            # so the other nineteen are guaranteed to meet a live lease instead
            # of arriving after the winner already finished and stored.
            everyone_else_done.wait(timeout=10)
            with runs_lock:
                runs["n"] += 1
            out = b'{"ok":true}'
            start_response("200 OK", [("Content-Type", "application/json"),
                                      ("Content-Length", str(len(out)))])
            return [out]

        gate = Gate(slow_app, store=self.store, lease=30)
        barrier = threading.Barrier(20)

        def worker():
            barrier.wait()
            results.append(call(gate, "/v1/charges", {"amount": 4200}, key="race"))
            if len(results) == 19:
                everyone_else_done.set()

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(runs["n"], 1, "the handler must run exactly once")
        statuses = sorted(status for status, _ in results)
        self.assertEqual(statuses.count(200), 1)
        self.assertEqual(statuses.count(409), 19)

        replay, payload = call(gate, "/v1/charges", {"amount": 4200}, key="race")
        self.assertEqual(replay, 200)
        self.assertEqual(payload, {"ok": True})

    def test_lost_response_after_the_charge_is_still_one_charge(self):
        gateway = Gateway(drop_response_on=(1,))
        app = Gate(ChargeApp(gateway, thread_key=True), store=self.store,
                   store_server_errors=False)
        first, _ = call(app, "/v1/charges", {"amount": 4200}, key="k1")
        self.assertEqual(first, 500)
        second, payload = call(app, "/v1/charges", {"amount": 4200}, key="k1")
        self.assertEqual(second, 200)
        self.assertTrue(payload["replayed"])
        self.assertEqual(gateway.ledger.count(), 1)

    def test_fingerprint_ignores_nothing(self):
        self.assertNotEqual(fingerprint("POST", "/a", b"1"), fingerprint("POST", "/b", b"1"))
        self.assertNotEqual(fingerprint("POST", "/a", b"1"), fingerprint("POST", "/a", b"2"))
        self.assertEqual(fingerprint("POST", "/a", b"1"), fingerprint("POST", "/a", b"1"))


if __name__ == "__main__":
    unittest.main()
