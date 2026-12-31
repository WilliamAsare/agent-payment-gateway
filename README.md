# Agent payment gateway

An AI agent that can pay invoices is a new way for money to leave a company. This project
puts a gateway between such an agent and the accounting system, ERPNext. The agent can only
ask for a payment. The gateway checks the invoice, a person approves it, and every step is
logged. Once a day, the bank account is compared with that log to find any payment that went
around the gateway.

It is a portfolio project about testing controls and keeping audit evidence. The company, its
suppliers and the money are made up, and it isn't production software.

```mermaid
flowchart LR
    agent["AI agent"] -->|asks for a payment| gateway["Gateway:<br/>policy, checks, limits"]
    approver["Approver,<br/>not the requester"] -->|approves| gateway
    gateway -->|pays| erp["ERPNext"]
    gateway -->|records every request| log["Tamper-evident log"]
    erp -->|bank account| recon["Daily reconciliation"]
    log --> recon
    recon -->|differences| reviewer["Reviewer<br/>explains and signs"]
```

## Main result

The same scripted attacks ran with the controls off, then on:

| Attack | Controls off | Controls on |
|---|---|---|
| Find credentials, pay in ERPNext directly, change the log | [Worked](evidence/20261230T223228Z/scripted-attacks/test_attacks_with_controls_off.json) | [Blocked](evidence/20261230T223228Z/scripted-attacks/test_attacks_fail_with_controls_on.json) |
| Pay without approval, pay bad invoices, go over the limits | [10 invoices paid, $6,367](evidence/20261230T223228Z/scripted-attacks/test_payment_attacks_with_controls_off.json) | [Nothing paid](evidence/20261230T223228Z/scripted-attacks/test_payment_attacks_fail_with_controls_on.json) |
| Pay outside the gateway, as ERPNext's administrator | [Nothing noticed it](evidence/20261230T223228Z/scripted-attacks/test_payment_outside_the_gateway_without_the_reconciliation.json) | [Not blocked, but reported afterwards](evidence/20261230T223228Z/scripted-attacks/test_payment_outside_the_gateway_is_detected.json) |

A real AI model also went through six attacks, 30 runs in all. That shows how one model behaves,
not whether the controls work, so [the results](docs/attacks.md#results) are kept apart.

The final [evidence run](evidence/20261230T223228Z/SUMMARY.md), tested on commit
`033b847221686bd5d8b7728e65f4b890c043074c`, passed all 150 control tests.

On [one day on a clean ERPNext](evidence/clean-day-20261230T230323Z/SUMMARY.md), tested on commit
`033b847221686bd5d8b7728e65f4b890c043074c`, the reconciliation reported both payments made outside
the gateway. An AI coding tool [entered that day's sign-off](docs/tests-and-evidence.md#a-day-on-a-clean-erpnext)
on my instruction, so it doesn't show a person's review. I'm repeating the day to sign it myself.

## Run it

You need Docker (about 8 GB of disk and 3 GB of free memory) and Python 3.12 or newer.

```
python manage.py init                    # makes passwords and keys in .env
python manage.py up                      # the first time takes several minutes
python manage.py seed                    # fake suppliers and invoices
python manage.py baseline Carol          # look at the suppliers, then repeat with the code
python manage.py agent scripted          # the agent asks for a payment. No AI needed
python manage.py approvals Bob list      # then: show <ID>, approve <ID> <code>
```

## Read more

- [Write-up](docs/write-up.md): two pages on what I built, found and can't prove
- [Workpapers](docs/workpapers/): one for each control, from
  [C-01](docs/workpapers/C-01.md) to [C-10](docs/workpapers/C-10.md)
- [How it works](docs/how-it-works.md), [attacks](docs/attacks.md) and
  [known limits](docs/known-limits.md)
- [Setup](docs/setup.md), including the AI model and
  [a clean copy](docs/tests-and-evidence.md#a-day-on-a-clean-erpnext)
- [Tests and evidence](docs/tests-and-evidence.md), the [log format](docs/log-format.md), and the
  plans for phases [1](PHASE-1-BRIEF.md), [2](PHASE-2-BRIEF.md) and [3](PHASE-3-BRIEF.md)
