# Tests and evidence

What the tests do for each control, and what an evidence run contains.

## Running the tests

```
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt      # Windows: .venv\Scripts\pip
.venv/bin/python manage.py evidence                # Windows: .venv\Scripts\python
```

Set `TESTER_NAME` in `.env` first. It is saved in the evidence as the person who ran
the tests.

This runs every test in about 19 minutes, plus 8 for the AI attacks if a model is set,
and writes `evidence/<UTC time>/`:

| File | Contents |
|---|---|
| `SUMMARY.md` | Every test with its result, and whether the run is complete |
| `C-01/` to `C-10/` | For each test, a record (when, by whom, git commit, expected, actual, result, and for lists the query, count and completeness check) and a `.raw.json` with every command and ERPNext call |
| `scripted-attacks/` | A hostile program in the agent's container, with the controls on and off |
| `ai-attacks/` | What the AI model tried and what the gateway did |
| `supporting/` | The same records for tests outside the controls |
| `test-gateway-logs/` | The full log of every throwaway gateway, so each test payment can be traced |
| `supplier-baseline.json` | An exact copy of the approved baseline, to compare with the hash in the log |
| `verify-log.txt`, `unfinished.txt` | The state of the log after the tests |
| `MANIFEST.sha256` | A SHA-256 hash of each file. Check it with `sha256sum -c MANIFEST.sha256` in the folder |

Secrets are replaced by their names, and account numbers by their last four
digits. The manifest shows whether files changed after it was written, but
someone who can edit the files can also rewrite it.

A run is marked **NOT FINAL** if a test failed, the AI attacks didn't run, or
the code had uncommitted changes. Evidence folders are ignored by git; commit a
final one with `git add -f`.

`python manage.py check-evidence` fails if anything except documents (`docs/`, the README,
the briefs and the evidence itself) changed after the commit that the evidence run
tested. It also checks that the run is complete, committed and matches its manifest.

### A day on a clean ERPNext

The tests leave hundreds of cancelled payments behind, and the reconciliation reports all of
them. For a report that a person can really review, there is a second copy of everything,
with its own containers, data and secrets:

```
git clone . ../agent-payment-gateway-clean
cd ../agent-payment-gateway-clean
```

Before `init`, make a `.env` there with `COMPOSE_PROJECT_NAME=agent-payment-gateway-clean`, a
free `ERP_UI_PORT` and your `TESTER_NAME`. After the usual [setup](setup.md):

```
python manage.py clean-day            # makes the day and the report
python manage.py review Dana          # then explain each exception, and sign
python manage.py clean-day signed     # saves the evidence
```

The day has five payments through the gateway, a large invoice paid by a person, and one
invoice paid outside the gateway on purpose.

#### Why there are two signed days

I play Dana, the reviewer, on both days.

- **[First day](../evidence/clean-day-20261230T230323Z/SUMMARY.md).** An AI coding tool drafted the two
  explanations. I chose them, and the tool entered them and ran the sign command when I told it to.
  The log shows both explanations and the signature within 11 seconds. This shows that the steps
  work, not that a person reviewed the report. The log also has an earlier explanation, "your
  reason", which was a placeholder entered by mistake. A signed report can't be signed again, so I
  kept this day and made another.
- **[Second day](../evidence/clean-day-20261231T015238Z/SUMMARY.md).** I approved the supplier list,
  entered the explanations and signed the report. An AI assistant drafted the wording of both
  explanations, including the finding that the approval was weak. Before signing, I read the report
  and the approval file. So a person signed, but an AI drafted the review.
  - **The $1,800 payment.** I recorded [a decision](approvals/SEED-LARGE-1.md) before it was paid, but
    its reason was taken from an AI assistant's example. On the first day nobody had approved that
    payment, because the test made it.
  - **A replaced explanation.** The first one for that payment wrongly said that the decision was
    for another supplier. I replaced it before signing, and the log shows both.

The summaries always say that the person who ran the test also signed as Dana. For the first day,
that isn't the whole story.

`python manage.py workpapers` writes a page for each control in `docs/workpapers/`, from the
evidence runs named in the README. It never writes a conclusion, and keeps yours.

Without evidence, run `python -m pytest`. With `make`, `make evidence` and
`make test` do the same.

## C-01 tests

`tests/test_c01_no_direct_access.py` checks who can post payments in ERPNext,
that the agent can't reach ERPNext by name, IP address or through the host, that
the gateway can, and that the agent holds no ERPNext secrets. Two extra runs use
a throwaway agent container with the control switched off
(`tests/control-off/c01.yaml`) to show the checks can fail.

Known exception: ERPNext's built-in `Administrator` can always post payments.

## C-02 tests

`tests/test_c02_permission_proxy.py` compares the live policy with the one
committed to git (so it fails while a policy change is uncommitted), sends every allowed action, and sends 22 requests that
must be denied, checking that each is logged and ERPNext is unchanged. A
throwaway gateway with the policy check replaced
(`tests/control-off/policy_off.py`) shows the checks can fail. The gateway
itself has no setting that turns the policy off.

## C-03 tests

`tests/test_c03_tamper_evident_log.py` sends 50 known requests and accounts for
every entry, then changes copies of the log in six ways and checks that each is
detected. It also checks that an unwritable log stops payments, that 20
simultaneous requests keep the chain valid, and that a crash mid-payment is
listed. In the control-off run the attacker can also rewrite the anchors, and the
change goes unnoticed.

## C-04 tests

`tests/test_c04_human_approval.py` checks that a proposal pays nothing by itself; that
Alice, Carol and both agents are refused; that changing the amount or the bank account
after approval cancels it; that a used or expired approval is refused; and that 10
approvals at once make one payment. A throwaway gateway with approvals bypassed
(`tests/control-off/approvals_off.py`) shows the first check can fail.

`tests/test_payments_traced.py` runs last. It lists every payment by the gateway's
user that is submitted or was made during the run, and traces each to an approval by
someone else, dated before it, for the same invoice, supplier, amount and account. It
names the exceptions: payments from before the control, and those that control-off and
permission tests make on purpose. Cancelled test payments from earlier runs aren't
retraced; the evidence of those runs covers them.

Tests that make payments use throwaway gateways, each with its own log.

## C-05 tests

`tests/test_c05_payment_checks.py` proposes every open seeded invoice: those with a
purchase order pass, the rest are rejected. It then makes eight kinds of bad invoice and
a supplier missing from the baseline, and checks that each is rejected for the right
reason; changes one character of an invoice number and checks that the approver is
warned; and cuts ERPNext off at six points during the checks. A throwaway gateway with
the checks replaced (`tests/control-off/checks_off.py`) lets the same bad invoices
through to the approver.

## C-06 tests

`tests/test_c06_circuit_breaker.py` reaches the payment count and the dollar limit
exactly and then goes one over; splits a large payment into small ones; proposes a
payment above the single-payment cap; sends 20 proposals at once with 5 places left;
has the agent, Alice and Bob try to reset the breaker; and restarts the gateway while it
is tripped. With the limits switched off
(`tests/control-off/limits_off.py`), payment 11 goes through. The C-05 tests use higher
limits, because they propose more than a day's worth.

## C-10 tests

```
python -m pytest tests/test_c10_reconciliation.py
```

They reconcile a normal day; pay as Administrator with a payment entry and with a journal
entry; add a payment to a copy of the log; cancel a payment; date one last week; change the
log; make 105 payments; and cut ERPNext off partway. They also reuse an approval ID, change
each compared field, leave an outcome unknown, and try to post with `recon-svc`.

For the review, everyone else tries to sign, and Dana tries with an exception open. Days are
skipped, a report is signed late, and a signed report is changed and deleted. A large invoice
is paid by a person, explained and signed off. With C-10 limited to the gateway's own
payments (`tests/control-off/ledger_off.py`), money moved by Administrator goes unnoticed.

## Evidence runs

- [Final run](../evidence/20261230T223228Z/SUMMARY.md), on the finished code
- One day on a clean ERPNext: [the day I signed myself](../evidence/clean-day-20261231T015238Z/SUMMARY.md),
  and [the first one](../evidence/clean-day-20261230T230323Z/SUMMARY.md), with a sign-off that an AI
  coding tool entered
- Earlier: [phase 1](../evidence/20261230T071505Z/SUMMARY.md) and [phase 2](../evidence/20261230T182121Z/SUMMARY.md)
