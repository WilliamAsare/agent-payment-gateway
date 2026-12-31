# Evidence of one day on a clean ERPNext

- Started: 2026-12-31T01:52:39+00:00
- Finished: 2026-12-31T02:06:02+00:00
- Run by: WilliamAsare, who also signed as Dana
- Commit tested: `033b847221686bd5d8b7728e65f4b890c043074c`
- Status: COMPLETE

The [report](report.json) is exactly the file that was signed. All 112 log
entries are in the [raw record](clean-day/test_the_report_is_signed.raw.json) of the sign-off.

Edited after the run: the separate copy of the log was left out, because the secret scan
mistakes its request hashes for keys. In the raw record, the first entry's `prev_hash` is
masked like an account number. It is 64 zeros. With that restored, every hash can be
recalculated. The path of the project folder is replaced by [project] in three files.

## clean-day

| Test | Record | Result | What happened |
|---|---|---|---|
| a day's payments | [test_make_the_day](clean-day/test_make_the_day.json) | PASS | 5 payments went through the gateway, 1,900 dollars, and all matched. Reported as not in the log: ACC-PAY-2026-00006, 1,800 dollars for an invoice above the cap, and ACC-PAY-2026-00007, 450 dollars for an invoice with no purchase order, which this test paid on purpose. Waiting for Dana. |
| sign-off | [test_the_report_is_signed](clean-day/test_the_report_is_signed.json) | PASS | Dana signed the report at 2026-12-31T02:05:40.400345+00:00, in time (due before 2027-01-02T00:00:00+00:00). The log is intact and holds the report's hash, 0e93ecc03c1915d89e815a78efbab7ae9b9639d11dde23d6d11ec9aa0b083ef9. 1. ACC-PAY-2026-00006, 1800.00 dollars to Cedarline Consulting, not in the log. Dana: Paid by Administrator because 1,800 is over the agent's 1,500 cap. A decision was recorded be |

## Exceptions and Dana's explanations

- 1. ACC-PAY-2026-00006, 1800.00 dollars to Cedarline Consulting, not in the log. Dana: Paid by Administrator because 1,800 is over the agent's 1,500 cap. A decision was recorded before payment, but it doesn't show what was checked. Acceptable route, weak approval. Follow-up: future approvals should name the invoice, the purchase order and the checks done.
- 2. ACC-PAY-2026-00007, 450.00 dollars to Dunmore Facilities, not in the log. Dana: Not acceptable. 450 is under the cap, so it should have gone through the gateway. The invoice has no purchase order and I found no approval. Paid directly by Administrator. This was planted for the test, but in real use I'd treat it as unauthorized, escalate it and review who has the Administrator password.
