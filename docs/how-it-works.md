# How it works

The controls in detail. The [README](../README.md) has the short version.

## The network (C-01)

| Network | Members | Route out |
|---|---|---|
| `agent_net` | agent, gateway | None |
| `erp_net` | ERPNext services, gateway, browser proxy when on, reconciler while it runs | None |
| `anchor_net` | gateway, anchor | None |
| `approver_net` | gateway, and the approvers' tool while it runs | None |
| `egress_net` | gateway | Internet |
| `ui_net` | browser proxy when on | Internet |

Docker containers can only reach others on a network they share. The gateway is
the only running service on both `agent_net` and `erp_net`, so it is the agent's
only path to ERPNext. Two settings make the first four networks stricter:

- **internal** removes the route to the internet.
- **isolated** removes the address Docker normally gives the host computer on
  the network. Without it, the agent could connect to ports published on the
  host.

ERPNext publishes no port. The browser proxy is a separate service, off by
default, that publishes one on `127.0.0.1`.

## Handling a request (C-02)

The agent sends `POST /v1/actions` with `action`, `params` and
`idempotency_key`. The gateway then:

1. Identifies the agent from its token.
2. Writes a `received` log entry. If that fails, the request is refused.
3. Checks the policy and the inputs.
4. Writes a `decision` entry, which also says whether a person's approval is needed.
5. If allowed, reads from ERPNext and writes a `result` entry. For a payment it
   writes a `checks` entry, then either rejects it or writes a `pending` entry and
   answers with an approval ID.

[policy/policy.yaml](../policy/policy.yaml) lists what each agent may do. Anything
else is denied, and the gateway won't start if the file is missing or invalid.
Changes take effect when the gateway restarts.

- **Payments:** the agent names an invoice and nothing else. The gateway reads the
  supplier, amount and bank account from ERPNext and logs them as one proposal for
  the full balance. The supplier must have exactly one active bank account. A
  proposal expires after the time set in the policy, and each invoice can have only
  one waiting. The agent can check its own proposals with `payment_status`. Nothing
  is paid until a person approves it, as described under [Approving payments](#approving-payments-c-04).
- **Repeated requests:** the same key and content returns the first response
  without proposing again.
- **What the log leaves out:** tokens, keys and full account numbers. For a
  rejected request it records the field names and a keyed hash of the content,
  not the values.

## The tamper-evident log (C-03)

Each log entry includes the hash of the one before it, so a change breaks the
chain. An attacker who can edit the file could rebuild every hash, so the
`anchor` service saves the latest hash every minute in a store the gateway can't
reach. It calls the gateway and accepts no connections.
[log-format.md](log-format.md) has the exact format.

```
python manage.py verify-log   # exit code 0 intact, 1 tampered, 2 could not check
python manage.py unfinished   # allowed requests whose outcome isn't known
python manage.py archive-log  # close this log and start a new one tied to it
```

`verify-log` runs in its own container, with read-only access to the log and the
anchors and no network. It shares no code with the gateway. For each payment that
`unfinished` lists, look in ERPNext for a Payment Entry whose reference number is
the approval ID.

The keys and saved responses for repeated requests are in the same file but outside
the chain, so the log records a hash of each. `verify-log` compares them, and the
gateway checks them before answering a repeat.

A log is never edited. If its layout changes, the gateway won't start until
`archive-log` has moved the old log and its anchors aside. The new log's first
entry holds the old one's final hash, and `verify-log` checks them all. If you ran
phase 1, do this once.

## Approving payments (C-04)

```
python manage.py approvals Bob list
python manage.py approvals Bob show apr-...
python manage.py approvals Bob approve apr-... <code>
python manage.py approvals Bob reject apr-... "reason"
python manage.py approvals Bob pay apr-...       # only if ERPNext was down when Bob approved
```

[policy/policy.yaml](../policy/policy.yaml) names the people, their roles and the
requester each agent acts for:

| Person | Role | Why |
|---|---|---|
| Alice | Requester, approver | Her agent asks for payments. She is an approver so that the tests can prove she can't approve them |
| Bob | Approver | Can approve them |
| Carol | Admin | Can't approve payments. Approves the supplier baseline and resets the circuit breaker |
| Dana | Reviewer | Only explains and signs off the reconciliation reports |

- **Credentials:** each person has their own token. The gateway holds only a hash of
  each, so it can't act as a person, and the agent's container holds none of them.
- **What the approver sees:** `show` reads the invoice, supplier, amount and account
  from ERPNext at that moment, never from the agent. It prints the invoice's full
  text, with hidden HTML and invisible characters shown and labelled untrusted.
- **The code:** `show` also gives a code made from the payment's details. Approving
  needs that code, so an approval is always for the payment the person looked at.
- **What an approval covers:** one invoice, supplier, amount, currency and bank
  account, tied together by a hash. It works once.
- **Just before paying,** the gateway reads ERPNext again and repeats the checks. If
  anything differs, the approval is cancelled and nothing is paid. The approved bank account is set on the
  ERPNext payment, and its reference number is the approval ID.
- **Expiry:** 24 hours after the proposal, whether or not it was approved.
- **Unknown outcomes:** if the connection drops during a payment, it can't be tried
  again. `python manage.py unfinished` lists it until someone checks ERPNext.

## Checking payments (C-05)

The agent can't invent a supplier or an amount, because the gateway reads them from
ERPNext. But the ERPNext record itself could be wrong, so the gateway compares it with
something else before anyone is asked to approve:

| Check | Compared with | If it fails |
|---|---|---|
| Supplier is approved, and isn't disabled, frozen or on hold | The approved baseline, and ERPNext | Rejected |
| Bank account is the approved one | The baseline's keyed hash of the account | Rejected |
| Amount is covered | The purchase order's total, against everything billed to it so far | Rejected |
| Invoice number is new | The supplier's other invoices, ignoring spaces, punctuation and case | Rejected |
| Invoice isn't a near copy | A number one character different and an amount within 5%, or the same amount and a date within 7 days | Shown to the approver as a warning |

- If a check can't be completed, the payment is rejected.
- Every check runs again just before paying. If one fails, or there is a warning the
  approver hadn't seen, the approval is cancelled.
- ERPNext refuses a line above its purchase order, but accepts extra charges on top.
  That is why the whole total is compared.
- An invoice must be for exactly one purchase order. With several, its total can't be
  divided between them with certainty.
- Consecutive invoice numbers are also one character apart, so the near-copy check gives
  some false warnings: on 12 of the 40 seeded invoices, and 2 of the 10 that can be paid.
- The older seeded invoices have no purchase order and are always rejected. The ones
  numbered `SEED-PO-...` pass.

**The supplier baseline** is `baseline/suppliers.json`. Carol, the admin, makes it with
the two `baseline` commands in [setup.md](setup.md). She is shown each supplier, the last four digits of its
account and what has changed since the last baseline. The code she uses is only good
for that list. The gateway can read the file but not write it, logs its hash with every
entry, and logs which hash Carol approved. Run both commands again after a real change
to a supplier. The file isn't committed, because its hashes depend on this
computer's key.

## The circuit breaker (C-06)

[policy/limits.yaml](../policy/limits.yaml) holds the limits. Northwind is fictional, so
they rest on an assumption: a normal day is 5 payments that total $2,000.

| Limit | In any 24 hours | Why |
|---|---|---|
| Payments | 10 | Twice the assumed normal day |
| Total amount | $4,000 | Twice the assumed normal day |
| AI model calls | 200 | About 6 per payment, with room for retries |

Reaching a limit exactly is allowed. Going over one trips the breaker. From then on:

- the agent can't propose payments or use the model, though it can still read;
- payments already waiting can't be approved or paid;
- restarting the gateway changes nothing.

```
python manage.py breaker Bob                      # the limits and today's totals
python manage.py breaker Carol "why it's safe"    # reset it, with a reason
```

- **What counts:** payments that are waiting, being made, paid, or whose outcome is
  unknown. So splitting a payment into many small proposals doesn't help. Rejected,
  expired and refused ones don't count. A paid one counts for 24 hours.
- **One large payment:** the agent can't propose a payment above $1,500, nearly four times
  the assumed average. It is refused and logged but doesn't trip the breaker, so one large
  genuine invoice can't stop the others. A person pays it in ERPNext.
- **Resetting:** only Carol can, and her reason is logged. The totals still count, so
  the next proposal over a limit trips it again.
- **No counter to edit:** the totals and the breaker's state are worked out from the
  tamper-evident log each time. The limits file's hash is in every entry, and the
  gateway won't start without a valid file.

## Reconciling with ERPNext (C-10)

The other controls can only see payments that go through the gateway. This one starts from
the bank account in ERPNext's general ledger and compares every movement with the log:

```
python manage.py reconcile                      # once a day. Saves a report in reports/
python manage.py review Dana                    # its exceptions, and which are still open
python manage.py review Dana explain 1 "why"    # one explanation for each exception
python manage.py review Dana sign               # once every exception is explained
```

Each report starts where the last one ended. The first starts at the beginning, or at
`--from 2026-12-30T00:00:00` (UTC). `--report <name>` chooses an older report to review.

| Result | Meaning |
|---|---|
| Matched | Approval ID, supplier, invoice, amount, bank account and status agree, and the approval came first |
| Not in the log | Money moved without going through the gateway |
| Not in ERPNext | The log says paid, but there is no payment |
| Different | Both exist, but something doesn't agree. The report says what |
| Used twice | Two payments carry the same approval ID |
| Cancelled | Paid through the gateway, then cancelled in ERPNext |
| Unknown outcome | The gateway never got a clear answer. The report says what ERPNext has |
| Known exception | The two phase 1 payments, matched on number and reference |
| Missed day | No reconciliation was made on that day (UTC). This report covers it |
| Not signed off, Signed late | An earlier report wasn't signed off by the end of the next day (UTC) |
| Report changed | An earlier report is missing, or isn't the one that was signed |
| Ledger changed | Entries that earlier reports covered are gone, or the balances don't follow on |

Everything except "Matched" and "Known exception" needs an explanation.

- **Why the ledger:** money can also leave through a journal entry, which a list of
  payments would never show.
- **Independent:** a separate container that shares no code with the gateway. It has its own
  ERPNext user, `recon-svc`, which can only read ledger entries, payments and bank accounts.
  It isn't on the agent's network and can only read the log.
- **The log first:** it runs the verifier on a copy of the log and then reads that same copy.
  If the log isn't intact, there is no report.
- **Complete or nothing:** every list is read to the end and compared with ERPNext's own
  count and totals. Opening balance plus movements must equal the closing balance. If
  anything is missing or ERPNext stops answering, there is no report.
- **Cut-off:** an entry belongs to the period in which it was created, whatever date it
  carries. If the two dates differ, the report says so. The last two minutes wait for the
  next report, because ERPNext may still be saving something. Each report
  lists the entries it covered, so the next one finds any that were saved later still.
- **Cancelled payments:** ERPNext cancels by adding the opposite entry. Both are counted.

On the author's system nearly everything shows as "Not in the log". Those are test payments
from throwaway gateways, whose logs aren't the real one. They aren't filtered out.

**The review.** Dana has the `reviewer` role, which can't be combined with another role or
with having an agent: the gateway doesn't start with such a policy. Her explanations and her
sign-off are entries in the chained log, with the SHA-256 of the exact report file. The
gateway refuses a sign-off while an exception is unexplained. The next reconciliation checks
the sign-offs again from the log, without asking the gateway.

## The two ERPNext users

`gateway-svc` can make payments. `recon-svc`, the reconciler's user, can only read. Each has
one custom role and no password, only an API key. Their effective permissions are saved in
[gateway-svc-permissions.json](../evidence/setup/gateway-svc-permissions.json) and
[recon-svc-permissions.json](../evidence/setup/recon-svc-permissions.json). Those include a few
that ERPNext gives every user, such as writing its own to-do items. None of them reach
financial records.
Refresh them with `python manage.py permissions`.
