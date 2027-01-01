<h1 align="center">idemgate</h1>

<p align="center"><b>One key, one charge, however many retries.</b></p>

<p align="center">
  <img alt="python" src="https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-2fd6a0?labelColor=161b22&style=flat-square"/>
  <img alt="tests" src="https://img.shields.io/badge/tests-21%20passing-2fd6a0?labelColor=161b22&style=flat-square"/>
  <img alt="dependencies" src="https://img.shields.io/badge/dependencies-none-6fa8ff?labelColor=161b22&style=flat-square"/>
  <img alt="license" src="https://img.shields.io/badge/license-MIT-6fa8ff?labelColor=161b22&style=flat-square"/>
  <img alt="pattern" src="https://img.shields.io/badge/pattern-idempotency%20key-e6b566?labelColor=161b22&style=flat-square"/>
</p>

<p align="center">
  <a href="#1-the-loop">The loop</a> &nbsp;|&nbsp;
  <a href="#2-what-stripe-documents">Teardown</a> &nbsp;|&nbsp;
  <a href="#3-the-failure-this-repo-reproduces">The failure</a> &nbsp;|&nbsp;
  <a href="#4-how-the-gate-works">The gate</a> &nbsp;|&nbsp;
  <a href="#6-what-this-does-not-solve">Limits</a> &nbsp;|&nbsp;
  <a href="#7-reproduce">Reproduce</a>
</p>

<p align="center">
  <img src="assets/header.svg" alt="idemgate" width="100%"/>
</p>

---

## Overview

| | |
|---|---|
| **The loop** | `POST /v1/charges` with an `Idempotency-Key`, retried after a lost response |
| **The question** | When a retry arrives, what should the server do: run the work again, or answer from a record? |
| **What this repo is** | A working WSGI idempotency gate, a stand-in processor that can lose a response after the charge, and a teardown of the loop Stripe documents |
| **Stack** | Python standard library only. `sqlite3`, `wsgiref`-free WSGI, `unittest`. No dependencies. |
| **Result** | Three of four implementations double charge a customer for one intent. The fourth does not, and the difference is not where most people put it. |

> **The one-line version.** A gate in front of the handler deduplicates the
> *request*. The thing that has to be deduplicated is the *effect*, so the key
> has to travel all the way to the processor.

---

## 1. The loop

A client sends a charge. The connection dies before the response comes back.
Two worlds are indistinguishable from the client's chair: the request never
arrived, or the charge was created and the answer was lost. Retry and you
might charge twice. Do not retry and the customer's payment may never happen.

The idempotency key is the client's statement that two attempts are one
intent. The server keeps a row per key and answers the second attempt from
that row.

<p align="center">
  <img src="assets/loop.svg" alt="State machine of one idempotency key" width="100%"/>
</p>

Four decisions come out of that state machine: run the handler, replay the
stored response, refuse because the key was used with different parameters,
or refuse because another attempt already holds the key.

---

## 2. What Stripe documents

Read on 1 January 2027 from
[Stripe's API reference](https://docs.stripe.com/api/idempotent_requests).
These are the facts the design rests on:

- The **client** generates the key. V4 UUIDs suggested, up to 255 characters,
  no sensitive data as a key.
- For API v1, Stripe saves the **status code and body** of the first request
  with that key, and retries return the saved response **including `500`
  errors**.
- Keys are removed after **at least 24 hours**; reusing a removed key is
  treated as a new request.
- Incoming parameters are compared with the original and a mismatch is an
  error.
- Nothing is saved when validation fails or when the request conflicts with
  one already executing, so those can be retried.
- All `POST` requests accept keys; keys on `GET` and `DELETE` do nothing.
- API v2 changes the promise: retries do not repeat successful work, and
  Stripe finishes failed or partially failed work and returns an updated
  response.

The full reading, including why each of those forces a particular design
choice, is in **[docs/teardown.md](docs/teardown.md)**.

---

## 3. The failure this repo reproduces

The scenario is one charge for 4200 cents. The processor creates it, then the
response is lost. The client retries with the same key, up to three attempts.
This is the real output of `python -m idemgate.demo`:

```
implementation                       | requests | charges | status
-------------------------------------+----------+---------+-------
no key at all                        | 2        | 2       | 200
gate, 5xx released                   | 2        | 2       | 200
gate, 5xx stored                     | 3        | 1       | 500
gate + key threaded to the processor | 2        | 1       | 200

charged the customer twice: no key at all, gate, 5xx released
```

<p align="center">
  <img src="assets/charges.svg" alt="Charges created for one customer intent" width="88%"/>
</p>

| implementation | what it does | why it fails, or why it holds |
|---|---|---|
| **no key at all** | the handler runs on every attempt | the retry is indistinguishable from a new charge |
| **gate, `5xx` released** | a correct middleware, a friendly failure policy: a `500` frees the key so the client can retry | the charge already happened before the `500`; the retry charges again |
| **gate, `5xx` stored** | the `500` is treated as the result of the intent and replayed | one charge, but the caller holds an error until the key expires. Safety bought with availability |
| **gate + key threaded** | the processor records the key next to the charge and returns the existing charge | the effect is deduplicated, not the request. One charge, and the retry gets the real object back |

Row 2 is the point. It is a well-written middleware with tests, and it still
double charges, because a lost response after the effect looks exactly like a
failed request.

---

## 4. How the gate works

```python
from idemgate import Gate, Store

app = Gate(charge_handler, store=Store("idempotency.db"), ttl=86400, lease=30)
```

For every request carrying an `Idempotency-Key`, the store answers with one
of four verdicts.

| verdict | condition | response |
|---|---|---|
| `execute` | no row, or the row expired, or its lease died | run the handler, store the response |
| `replay` | same key, same fingerprint, stored response | stored status and body, `Idempotent-Replayed: true` |
| `conflict` | same key, different fingerprint | `409`, `error.type = idempotency_error` |
| `in_flight` | another attempt holds the lease | `409` with `Retry-After` |

The fingerprint is the method, the path and the exact body, hashed. The key
alone is not the identity of a request; the key plus its parameters is.

Two properties do the real work:

- **Check and reservation are one transaction.** `Store.begin` runs inside
  `BEGIN IMMEDIATE`, so twenty threads racing on one key produce one
  `execute` and nineteen `in_flight`. Never two `execute`.
- **The lease bounds the attempt, not the key.** A worker that dies mid-charge
  must not wedge a key for 24 hours, so the reservation carries an expiry and
  can be taken over. The price is a promise the code cannot check: the lease
  must be longer than the handler's worst case, or a slow attempt is mistaken
  for a dead one and runs twice.

### Design decisions

| decision | alternative | why this one |
|---|---|---|
| store the response body, not a `done` flag | client re-fetches the object | the re-fetch is a second round trip and is not atomic with the check |
| fingerprint the parameters | key only | a key reused with different parameters is a bug; replaying silently hides it |
| `409` on conflict | return the first response anyway | the caller asked for something different; answering with something else is worse than failing |
| `409` + `Retry-After` while in flight | queue the duplicate and answer when the first finishes | queuing holds a connection for an unbounded time, and the client is already retrying |
| lease takeover after expiry | never take over | never taking over wedges the key for the full TTL after a crash |
| `5xx` stored by default | release the key on `5xx` | releasing is how you double charge, as row 2 above shows |

---

## 5. Tests

21 tests, standard library `unittest`, no network, no fixtures on disk.

```
$ PYTHONPATH=src python -m unittest discover -s tests -v
...
test_handle_ran_once_under_concurrency (test_gate.GateTest) ... ok
test_lost_response_after_the_charge_is_still_one_charge (test_gate.GateTest) ... ok
test_only_the_threaded_key_charges_once (test_demo.DemoTest) ... ok
...
----------------------------------------------------------------------
Ran 21 tests in 0.058s

OK
```

The two that matter:

- `test_handle_ran_once_under_concurrency` starts 20 threads on one key behind
  a barrier and asserts the handler ran exactly once, that exactly one caller
  got `200` and nineteen got `409`, and that a later retry replays.
- `test_lost_response_after_the_charge_is_still_one_charge` drops the response
  after the charge, asserts the first attempt returns `500`, the retry returns
  `200` with `replayed: true`, and the ledger holds one charge.

---

## 6. What this does not solve

- **No v2 style resume.** A stored `5xx` replays until it expires. Nothing
  finishes partially completed work.
- **Single node.** SQLite in one process; the atomic reservation is a local
  write lock. Across nodes the store needs the same guarantee (unique
  constraint plus conditional update).
- **No per-tenant key namespace.** Two tenants could collide on a key.
- **Retention is a plain delete.** `purge_expired()` exists and nothing calls
  it on a timer.
- **`4xx` is stored.** Stripe saves nothing when validation fails; here a
  handler `4xx` is stored and replayed. Usually harmless, not identical.

---

## 7. Reproduce

```bash
git clone https://github.com/DebasishKaran-1/idemgate.git
cd idemgate

PYTHONPATH=src python -m idemgate.demo          # the four-row table above
PYTHONPATH=src python -m unittest discover -s tests -v
```

Python 3.10 or newer. No install step, no dependencies.

### Repository structure

```
idemgate/
|-- src/idemgate/
|   |-- store.py       sqlite store: reserve, finish, release, expire, purge
|   |-- gate.py        WSGI middleware: the four verdicts
|   |-- gateway.py     stand-in processor: a ledger, a keyed dedupe, a lost response
|   `-- demo.py        the four implementations, measured
|-- tests/             21 tests, concurrency and lost-response included
|-- docs/teardown.md   the full teardown of the loop
|-- assets/            header, state machine, before/after chart (hand-written SVG)
`-- .github/workflows/tests.yml
```

---

## 8. Build log

Part of a daily build log: one product or engineering loop taken apart every
day, in its own public repo.

| day | target | what landed |
|---|---|---|
| 2027-01-01 | Stripe's idempotency loop | this repo: store, gate, stand-in processor, teardown, 21 tests |

---

<p align="center">
<sub>
Code and write-up produced with AI assistance and validated by the test suite
in this repo. The behaviour attributed to Stripe is quoted from their public
documentation; no Stripe code is used.
</sub>
</p>

<p align="center"><b>If a retry can create a second charge, the retry is not the bug. The missing record is.</b></p>
