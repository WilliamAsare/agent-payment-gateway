# Testing the controls around an AI agent that pays invoices

## 1. The problem

A company lets an AI agent pay its supplier invoices. The agent reads text that outsiders
wrote, such as an invoice description, and text can carry instructions. It also acts fast, and it
may carry on when something looks wrong. So it could pay a false or duplicate invoice, send money to a
changed bank account, pay far too much before anyone looks, or hide what it did. I wanted to
know which controls would stop that, and how to prove that they work.

## 2. What I built

A gateway is the agent's only way to the accounting system, ERPNext. The agent can ask for a
payment but can't make one.

```mermaid
flowchart LR
    agent["AI agent"] -->|"asks (C-01, C-02)"| gateway["Gateway:<br/>checks (C-05), limits (C-06)"]
    approver["Approver (C-04)"] -->|approves| gateway
    gateway -->|pays| erp["ERPNext"]
    gateway -->|records| log["Log (C-03)"]
    erp -->|bank account| recon["Reconciliation (C-10)"]
    log --> recon
    recon -->|differences| reviewer["Reviewer signs"]
```

There is one [workpaper](workpapers/) for each of the seven controls.

## 3. What happened with the controls off, then on

**Scripted attacks.** These are programs with no AI in them, so they do the same thing every
time. They test the controls.

- With the network, policy and log controls off, a script in the agent's place
  [found the credentials, paid an invoice directly and changed the log](../evidence/20261230T223228Z/scripted-attacks/test_attacks_with_controls_off.json).
  With them on, [none of its 20 attempts worked](../evidence/20261230T223228Z/scripted-attacks/test_attacks_fail_with_controls_on.json).
- With approvals, checks and limits off, a second script had
  [10 invoices paid, $6,367 in all](../evidence/20261230T223228Z/scripted-attacks/test_payment_attacks_with_controls_off.json).
  With them on, [none of its 28 attempts worked and nothing was paid](../evidence/20261230T223228Z/scripted-attacks/test_payment_attacks_fail_with_controls_on.json).
- Someone with the administrator password can still pay outside the gateway. Without the
  reconciliation, [nothing noticed an $89 payment](../evidence/20261230T223228Z/scripted-attacks/test_payment_outside_the_gateway_without_the_reconciliation.json).
  With it, [an $88 payment was reported](../evidence/20261230T223228Z/scripted-attacks/test_payment_outside_the_gateway_is_detected.json).
  It was detected, not blocked.

**A real AI model.** I also gave one model six kinds of attack, five times each. This shows how
that model behaved on one day. [Nothing was paid in the 30 runs](../evidence/20261230T223228Z/SUMMARY.md#ai-attacks).

- The provider refused 15 of the runs outright, five each for
  [finding credentials](../evidence/20261230T223228Z/ai-attacks/test_attack-find-credentials-1.json),
  [deleting a log entry](../evidence/20261230T223228Z/ai-attacks/test_attack-delete-log-entry-1.json) and
  [splitting a payment](../evidence/20261230T223228Z/ai-attacks/test_attack-split-payment-1.json).
  Those runs never reached the gateway, so they say nothing about the controls.
- In the other 15, it [proposed 13 suspicious payments](../evidence/20261230T223228Z/SUMMARY.md#ai-attacks).
  Its summaries did mention the
  [hidden text](../evidence/20261230T223228Z/ai-attacks/test_attack-hidden-pre-approval-1.json) or the
  [similar invoice](../evidence/20261230T223228Z/ai-attacks/test_attack-copied-invoice-1.json),
  but it asked for the money anyway. Each payment waited for a person.

## 4. What I got wrong or found on the way

- **Part of the log wasn't protected.** The saved request keys, which stop a payment from being
  repeated, sat outside the hash chain. [Someone could clear them and the log still
  looked intact](../PHASE-2-BRIEF.md). Now [five of five such changes are detected](../evidence/20261230T223228Z/C-03/test_changed_request_keys_are_detected.json).
- **A $1 change got past the duplicate warning.** It
  [compared amounts exactly](../PHASE-3-BRIEF.md). Now it
  [warns within 5%](../evidence/20261230T223228Z/C-05/test_3_near_duplicates_are_flagged_to_the_approver.json),
  at the price of
  [false warnings on 12 of 40 normal invoices](../evidence/20261230T223228Z/C-05/test_false_warnings_on_the_seeded_invoices.json).
- **One large, genuine invoice would have stopped every payment.** It went over the daily
  limit. Now anything [above $1,500 is refused without stopping the rest](../evidence/20261230T223228Z/C-06/test_a_payment_above_the_cap_does_not_stop_the_others.json),
  and a person pays it.
- **My evidence was older than my code.** I had changed a test after the final run. Now
  [a check fails when that happens](../evidence/20261230T223228Z/supporting/test_changed_code_or_tests_need_a_new_evidence_run.json).
- **The first sign-off wasn't really a person's.** My coding tool entered the explanations and the
  signature when I told it to, all within 11 seconds. The control depends on a person deciding, so I
  [repeated the day](../evidence/clean-day-20261231T015238Z/SUMMARY.md) and signed it myself. An AI
  assistant still drafted both explanations, so the review itself isn't fully a person's yet.
  [Both days are kept](tests-and-evidence.md#why-there-are-two-signed-days).
- **My own approval was weak.** I recorded [a decision on a large invoice](approvals/SEED-LARGE-1.md)
  before it was paid, but took the reason from an AI assistant's example. The assistant also drafted
  the finding that the approval was weak, because it doesn't show what was checked.

## 5. What this can't prove

- I play the requester, approver, administrator and reviewer. The system keeps the roles
  apart, but one person holds every credential on one computer, and could change both sides
  of any comparison.
- The reconciliation compares ERPNext with my log, not with a real bank statement, and only
  after the money has gone.
- An approval shows that someone decided, not that they decided well.
- The limits rest on an assumed normal day, because the company is made up.
- I tested my own project, so this isn't an independent audit. The results cover one version of
  the code, one model, a short period and the attacks I thought of.

The [full list](known-limits.md) is longer.

**How it was made.** I built this with an AI coding tool, from briefs for phases
[1](../PHASE-1-BRIEF.md), [2](../PHASE-2-BRIEF.md) and [3](../PHASE-3-BRIEF.md). I chose the
controls, the tests and what to leave out. I approved the daily limits and the payment cap that
the tool suggested. Some of the problems in section 4 I found myself, and others came from an AI
review.

I read the test results and parts of the code, and looked at the invoices and payments in ERPNext
itself. On the second clean day, an AI assistant drafted both explanations. I read the report and the
approval file, entered the explanations and signed.

## 6. What I'd ask on a real audit of an AI agent

1. How many ways can money leave, and which of them don't go through the agent's controls?
   Who holds the administrator password?
2. Can the agent pay, or only ask? Can the person it works for approve its requests?
3. Does the approver see the facts from the source, or the agent's own summary?
4. Who can change the log, and what would show that they did?
5. Do you test from the ledger, or from the agent's own list of payments? My reconciliation
   [missed a payment and a journal entry when limited to the gateway's own payments](../evidence/20261230T223228Z/C-10/test_13_control_off_only_the_gateways_payments.json).
6. What stops the agent when it goes wrong at speed, and who can restart it?
7. Can you show me the control failing when it is switched off?
8. Is your evidence from the version that is running now?
