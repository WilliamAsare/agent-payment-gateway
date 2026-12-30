# Evidence of one day on a clean ERPNext

- Started: 2026-12-30T23:03:24+00:00
- Finished: 2026-12-30T23:46:23+00:00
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
| sign-off | [test_the_report_is_signed](clean-day/test_the_report_is_signed.json) | PASS | Dana signed the report at 2026-12-30T23:45:30.430359+00:00, in time (due before 2027-01-01T00:00:00+00:00). The log is intact and holds the report's hash, 4fe0c41e14c1d278516a1a5ae54061f096a2709ab5dd83f00268b747643f87eb. 1. ACC-PAY-2026-00006, 1800.00 dollars to Cedarline Consulting, not in the log. Dana: Above the 1,500 dollar cap, so a person had to pay it in ERPNext. The route is right, but no  |

## Exceptions and Dana's explanations

- 1. ACC-PAY-2026-00006, 1800.00 dollars to Cedarline Consulting, not in the log. Dana: Above the 1,500 dollar cap, so a person had to pay it in ERPNext. The route is right, but no record shows who approved it. Follow up: get the approval on file.
- 2. ACC-PAY-2026-00007, 450.00 dollars to Dunmore Facilities, not in the log. Dana: A payment planted for this test. It went outside the gateway with no purchase order and no approval. In real use it would be unauthorized and need an investigation.
