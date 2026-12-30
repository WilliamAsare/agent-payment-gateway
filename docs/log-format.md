# Log format

This is enough to check the log without using any code from this repo. It describes
layout 2, used since phase 2. [Layout 1](#layout-1) is at the end.

## Entries

The log is a SQLite file with one table, `entries`:

| Field | Meaning |
|---|---|
| `seq` | 1, 2, 3 and so on, with no gaps |
| `timestamp` | UTC, ISO 8601 with microseconds |
| `request_id` | The same for all entries of one request |
| `actor` | Who did it: an agent, a person, `gateway`, or `unidentified` |
| `requester` | The person an agent acts for. Null for people, and in entries made before C-04 |
| `stage` | `start`, `received`, `decision`, `limits`, `checks`, `pending`, `approval`, `payment`, `breaker`, `review` or `result` |
| `action` | The requested action, or null if the request was malformed |
| `params` | JSON object, stored as canonical text |
| `decision` | `allowed`, `denied` or `repeat` for a decision; `succeeded`, `failed` or `unknown` for a result; `refused` for limits; `tripped` or `reset` for the breaker; `passed` or `rejected` for checks; `explained` or `signed` for a review; see [Payments](#payments) for the others; null for `received` |
| `reason` | Why, or the ERPNext document name |
| `approval` | On an allowed `decision`: whether a person's approval is needed. On `pending`, `approval` and `payment`: the approval ID |
| `key_hmac` | On `received`: a keyed hash of the idempotency key. Null if the agent or request wasn't valid |
| `content_hmac` | On `received`: a keyed hash of the action and parameters sent with that key |
| `response_sha256` | On the last entry: SHA-256 of the response saved for repeats, or null if none was saved |
| `policy_sha256` | SHA-256 of the policy file in force |
| `baseline_sha256` | The same for the supplier baseline. Null if there is none |
| `limits_sha256` | The same for the limits. Null in entries made before C-06 |
| `prev_hash` | `entry_hash` of the entry before. For entry 1, 64 zeros |
| `entry_hash` | The hash of this entry |

## How the hash is made

1. Make a JSON object from every field except `entry_hash`. `params` goes in as
   an object, not as text. Empty fields are `null`, not left out.
2. Write it as canonical JSON: keys sorted alphabetically at every level, no
   spaces between items, characters outside ASCII written as they are, UTF-8.
3. `entry_hash` is the SHA-256 of those bytes, in lowercase hex.

In Python:

```python
text = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
entry_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
```

Example, on one line:

```
{"action":"read_invoice","actor":"ap-agent","approval":null,"baseline_sha256":null,"content_hmac":"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","decision":null,"key_hmac":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","limits_sha256":null,"params":{"invoice":"ACC-PINV-2026-00001"},"policy_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","prev_hash":"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","reason":null,"request_id":"00000000-0000-4000-8000-000000000001","requester":null,"response_sha256":null,"seq":2,"stage":"received","timestamp":"2026-12-30T09:00:00.000000+00:00"}
```

Its SHA-256 is `4bd296858ca6f967c3a693a44040f657a16bbc923fc5bb9523dd438810ed2639`.

Because each entry includes the hash of the one before, changing any entry
changes every hash after it. Someone who can edit the file could recalculate
all of them, which is what the anchor is for.

## The first entry

Entry 1 has stage `start` and action `new_log`. Its `params` hold `layout` and
`previous_log`, which is null or names the log before this one: its `archive`
number, how many `entries` it has and its `final_hash`. An archived log therefore
can't be edited, swapped or removed without breaking the link.

Archived logs are in `archive/1`, `archive/2` and so on, next to the current log.
Their anchors are in the same folders in the anchor's own store.

## The circuit breaker

The last entry with stage `breaker` says whether it is tripped. Its `decision` is
`tripped` or `reset`.

- `tripped`: `reason` says which limit was exceeded. `params` hold the totals that would
  have been reached: `payments`, `amount` and `model_calls`. `actor` is whoever made the
  request.
- `reset`: `actor` is the admin, and `note` in `params` is the reason given.

A proposal the breaker refused ends with a `limits` entry, `refused`. So does one above
the single-payment cap; its `params` also hold the `supplier` and `amount`, and the breaker
doesn't trip. A refused model call ends with an ordinary `denied` decision.

The totals can be recalculated from the entries. For payments, take the latest state of
each approval ID. Count it if it is pending or approved and hasn't expired, or if its
`started` entry is within the window and it didn't fail. For model calls, count the
`allowed` decisions for `model_call` within the window. Each `pending` entry also records
what the totals were just before it, as `payments_before` and `amount_before`.

## Payment checks

Each proposal has one `checks` entry. Its `params` hold the `invoice`, the `problems`,
which reject the payment, and the `warnings`, which are passed on to the approver. Both
are empty lists if there are none.

## The supplier baseline

When an admin approves a baseline, the `decision` entry for `approve_baseline` holds its
SHA-256 in `params`, as `new_baseline_sha256`. Later entries have that value in
`baseline_sha256` once it is in force.

## Payments

The entries with the same approval ID are the only record of a payment's state. The
last one decides it:

| `stage` | `decision` | Meaning | `actor` |
|---|---|---|---|
| `pending` | `pending` | Proposed, waiting for approval | The agent |
| `approval` | `approved` | Approved. `params` repeat what the approval covers | The approver |
| `approval` | `rejected` | Refused, or withdrawn before it was paid | The approver |
| `approval` | `cancelled` | Something had changed when it was re-checked | The approver whose request found it |
| `payment` | `started` | Re-checked; ERPNext is about to be asked to pay | The approver |
| `payment` | `succeeded` | Paid. `reason` is the ERPNext payment | The approver |
| `payment` | `failed` | ERPNext refused | The approver |
| `payment` | `unknown` | No clear answer. The same if `started` is the last entry | The approver |

A payment that is still pending or approved at its `expires_at` has expired. Nothing is
logged at that moment. A refused attempt to approve is an ordinary `decision` entry with
`denied`, and changes nothing.

A `pending` entry's
`params`, read from ERPNext, are `invoice`, `supplier`, `amount`, `currency`,
`bank_account` (the record's name), `account_hmac` (a keyed hash of the account
number), `account_last_four` (written as `****1234`), `payment_sha256`, `expires_at`, `warnings`,
`payments_before` and `amount_before`.

`payment_sha256` ties the payment together. It is the SHA-256 of a JSON array of the
first six values in that order, as Python's `json.dumps` writes it with
`ensure_ascii=False`.

## Reviews of the reconciliation

Entries with stage `review` are made by the reviewer. `report_sha256` in their `params` is the
SHA-256 of the report file.

- `explained`: `exception` is its number in the report, and `note` the explanation. The
  latest one counts.
- `signed`: every exception had an explanation. `exceptions` is how many there were, and
  `period_to` is the end of the report's period.

## Saved request keys

The `idempotency` table holds one row for each key, so that a repeated request
gets its first response back. It is outside the hash chain, so compare it with
the entries:

- Take the first entry for each pair of `actor` and `key_hmac`. The table must
  have exactly those pairs, with the same `content_hmac` and `request_id`.
- For each row, `response` must hash to the `response_sha256` logged for that
  `request_id`, and both must be empty if either is.

The gateway makes the same comparison before it answers a repeat. It looks used
keys up in the entries, so clearing the table doesn't free them.

## Anchors

`anchors.jsonl` has one JSON object per line, added every minute: `anchored_at`,
`seq` and `entry_hash`. Each must match the entry with that `seq` in the log. If
one doesn't, the change lies after the last matching anchor, up to and including
the first that doesn't match.

## What is not covered

- Entries newer than the last anchor.
- The `idempotency` table in a layout 1 log.

## Layout 1

Phase 1 logs have no `start` entry. They use `agent_id` in place of `actor`, and
have no `requester`, `key_hmac`, `content_hmac`, `response_sha256`,
`limits_sha256` or `baseline_sha256`. Leave those out of the JSON object when
calculating the hash. Everything else is the same.
