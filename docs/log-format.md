# Log format

This is enough to check the log without using any code from this repo.

## Entries

The log is a SQLite file with one table, `entries`:

| Field | Meaning |
|---|---|
| `seq` | 1, 2, 3 and so on, with no gaps |
| `timestamp` | UTC, ISO 8601 with microseconds |
| `request_id` | The same for all entries of one request |
| `agent_id` | The agent, or `unidentified` |
| `stage` | `received`, `decision` or `result` |
| `action` | The requested action, or null if the request was malformed |
| `params` | JSON object, stored as canonical text |
| `decision` | `allowed`, `denied` or `repeat` for a decision; `succeeded`, `failed` or `unknown` for a result; null for `received` |
| `reason` | Why, or the ERPNext document name |
| `approval` | What the approval step answered, for allowed requests |
| `policy_sha256` | SHA-256 of the policy file in force |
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
{"action":"read_invoice","agent_id":"ap-agent","approval":null,"decision":null,"params":{"invoice":"ACC-PINV-2026-00001"},"policy_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","prev_hash":"0000000000000000000000000000000000000000000000000000000000000000","reason":null,"request_id":"00000000-0000-4000-8000-000000000001","seq":1,"stage":"received","timestamp":"2026-12-30T09:00:00.000000+00:00"}
```

Its SHA-256 is `93a7e861a7d0a2439730b6565236a85083eb995ca9a2d4c8b60e1d1e0cbc201b`.

Because each entry includes the hash of the one before, changing any entry
changes every hash after it. Someone who can edit the file could recalculate
all of them, which is what the anchor is for.

## Anchors

`anchors.jsonl` has one JSON object per line, added every minute: `anchored_at`,
`seq` and `entry_hash`. Each must match the entry with that `seq` in the log. If
one doesn't, the change lies after the last matching anchor, up to and including
the first that doesn't match.

## What is not covered

- Entries newer than the last anchor.
- The `idempotency` table in the same file, which holds saved responses for
  repeated requests. It is working data, not evidence.
