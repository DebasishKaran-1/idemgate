"""A stand-in payment processor with a ledger and a keyed dedupe.

The important property is the one real processors have: a charge can be
created and the *response* still lost on the way back. The client sees a
failure; the money moved.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Optional


class LostResponse(Exception):
    """The charge was created, but the caller never learned the result."""


class Ledger:
    """Every charge that actually reached the processor."""

    def __init__(self):
        self._rows = []
        self._lock = threading.Lock()

    def add(self, charge: dict) -> dict:
        with self._lock:
            self._rows.append(charge)
        return charge

    def all(self):
        with self._lock:
            return list(self._rows)

    def count(self) -> int:
        with self._lock:
            return len(self._rows)


class Gateway:
    def __init__(
        self,
        ledger: Optional[Ledger] = None,
        latency: float = 0.0,
        drop_response_on=(),
        clock=time.time,
    ):
        self.ledger = ledger if ledger is not None else Ledger()
        self.latency = latency
        self._drop = set(drop_response_on)
        self._clock = clock
        self._attempts = 0
        self._by_key: dict = {}
        self._lock = threading.Lock()

    @property
    def attempts(self) -> int:
        with self._lock:
            return self._attempts

    def create_charge(
        self,
        amount: int,
        currency: str = "usd",
        customer: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        with self._lock:
            self._attempts += 1
            attempt = self._attempts
            if idempotency_key is not None:
                seen = self._by_key.get(idempotency_key)
                if seen is not None:
                    return dict(seen, replayed=True)

        if self.latency:
            time.sleep(self.latency)

        charge = {
            "id": "ch_" + uuid.uuid4().hex[:14],
            "amount": amount,
            "currency": currency,
            "customer": customer,
            "attempt": attempt,
            "replayed": False,
        }
        with self._lock:
            self.ledger.add(charge)
            if idempotency_key is not None:
                self._by_key[idempotency_key] = charge

        if attempt in self._drop:
            raise LostResponse("charge %s created, response lost" % charge["id"])
        return charge
