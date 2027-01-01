"""SQLite-backed idempotency store.

A key moves through exactly one path::

    (absent) --begin--> reserved --finish--> succeeded | failed
                           |
                           +--release--> (absent)

Every transition runs inside one ``BEGIN IMMEDIATE`` transaction, so two
threads racing on the same key can never both observe ``(absent)``.
"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

EXECUTE = "execute"
REPLAY = "replay"
CONFLICT = "conflict"
IN_FLIGHT = "in_flight"

SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency (
    key              TEXT PRIMARY KEY,
    fingerprint      TEXT NOT NULL,
    state            TEXT NOT NULL CHECK (state IN ('reserved', 'succeeded', 'failed')),
    owner            TEXT,
    lease_expires_at REAL,
    response_code    INTEGER,
    response_body    TEXT,
    created_at       REAL NOT NULL,
    expires_at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idempotency_expiry ON idempotency (expires_at);
"""


@dataclass(frozen=True)
class Record:
    key: str
    fingerprint: str
    state: str
    response_code: Optional[int]
    response_body: Optional[str]
    created_at: float
    expires_at: float


@dataclass(frozen=True)
class Decision:
    """What the store tells the gate to do with one incoming request."""

    verdict: str
    record: Optional[Record] = None
    retry_after: Optional[int] = None
    owner: Optional[str] = None

    @property
    def execute(self) -> bool:
        return self.verdict == EXECUTE


def _record(row: sqlite3.Row) -> Record:
    return Record(
        key=row["key"],
        fingerprint=row["fingerprint"],
        state=row["state"],
        response_code=row["response_code"],
        response_body=row["response_body"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


class Store:
    """The durable half of the loop: keys, fingerprints, states, responses."""

    def __init__(self, path: str = ":memory:", clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    # -- reads ---------------------------------------------------------
    def get(self, key: str) -> Optional[Record]:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM idempotency WHERE key = ?", (key,)
            ).fetchone()
        return _record(row) if row is not None else None

    def count(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) AS n FROM idempotency").fetchone()
        return int(row["n"])

    # -- transitions ---------------------------------------------------
    def begin(
        self,
        key: str,
        fingerprint: str,
        ttl: float = 86400.0,
        lease: float = 30.0,
    ) -> Decision:
        """Reserve the key, or say why the request may not run."""
        now = self._clock()
        owner = uuid.uuid4().hex
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT * FROM idempotency WHERE key = ?", (key,)
                ).fetchone()

                if row is not None and row["expires_at"] <= now:
                    self._db.execute("DELETE FROM idempotency WHERE key = ?", (key,))
                    row = None

                if row is not None:
                    if row["fingerprint"] != fingerprint:
                        self._db.execute("ROLLBACK")
                        return Decision(CONFLICT, record=_record(row))
                    if row["state"] in ("succeeded", "failed"):
                        self._db.execute("ROLLBACK")
                        return Decision(REPLAY, record=_record(row))
                    lease_until = row["lease_expires_at"] or 0.0
                    if lease_until > now:
                        self._db.execute("ROLLBACK")
                        return Decision(
                            IN_FLIGHT,
                            record=_record(row),
                            retry_after=max(1, math.ceil(lease_until - now)),
                        )
                    # The reservation outlived its lease: the worker died.
                    self._db.execute(
                        "UPDATE idempotency SET owner = ?, lease_expires_at = ? WHERE key = ?",
                        (owner, now + lease, key),
                    )
                    self._db.execute("COMMIT")
                    return Decision(EXECUTE, record=_record(row), owner=owner)

                self._db.execute(
                    "INSERT INTO idempotency (key, fingerprint, state, owner,"
                    " lease_expires_at, created_at, expires_at)"
                    " VALUES (?, ?, 'reserved', ?, ?, ?, ?)",
                    (key, fingerprint, owner, now + lease, now, now + ttl),
                )
                self._db.execute("COMMIT")
                return Decision(EXECUTE, owner=owner)
            except Exception:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise

    def finish(
        self,
        key: str,
        owner: str,
        response_code: int,
        response_body: str,
        ttl: float = 86400.0,
    ) -> bool:
        """Attach the response to the key. False when the lease was lost."""
        state = "failed" if response_code >= 500 else "succeeded"
        now = self._clock()
        with self._lock:
            cur = self._db.execute(
                "UPDATE idempotency SET state = ?, response_code = ?, response_body = ?,"
                " owner = NULL, lease_expires_at = NULL, expires_at = ?"
                " WHERE key = ? AND owner = ?",
                (state, response_code, response_body, now + ttl, key, owner),
            )
        return cur.rowcount == 1

    def release(self, key: str, owner: str) -> bool:
        """Drop the reservation so a retry may execute again."""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM idempotency WHERE key = ? AND owner = ?", (key, owner)
            )
        return cur.rowcount == 1

    def purge_expired(self) -> int:
        now = self._clock()
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM idempotency WHERE expires_at <= ?", (now,)
            )
        return cur.rowcount
