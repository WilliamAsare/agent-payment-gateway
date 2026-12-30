# Phase 3 brief: fixes, payment reconciliation and the write-up

Phases 1 and 2 built C-01 to C-06. This phase closes four review findings, adds C-10, and turns the project into something a hiring manager can read in five minutes.

| Part | What it delivers |
|---|---|
| A | Four fixes from the phase 2 review |
| B | C-10 Payment reconciliation: finds any payment that got around the gateway |
| C | A short write-up, workpapers and a shorter README |

## How to work with me

- Restate the plan and list your questions first. Don't write code until I reply.
- One milestone at a time. Commit it, show me the test output, then stop.
- If something here doesn't fit the existing code, tell me. Don't quietly work around it.
- Never weaken a test to make it pass. All phase 1 and 2 tests must still pass, except where this brief changes the behaviour. List those tests before you change them.

## Out of scope

C-07, C-08, C-09, Stripe and a web UI.

## Decisions I need to make

Ask me about these before you start:

1. **The daily limits, with a business reason.** Northwind is fictional, so I'll write down an assumed normal daily spend and set the limits from it.
2. **The single-payment cap** (see A3).
3. **How long the reviewer has** to clear a reconciliation. Suggested: by the end of the next day.

## Part A: four fixes

**A1. Limits need a business reason.** `policy/limits.yaml` explains the $5,000 by the size of the seeded invoices. Replace that with my assumption about normal daily spend, labelled as an assumption. Choose the limits from the assumption, not from what makes the tests convenient.

**A2. Near-duplicates with a slightly different amount.** An invoice number one character apart only gives a warning if the amount is identical. A $1 difference gives none.

- Warn when the number is one character apart and the amounts are within 5%.
- Consecutive invoice numbers are also one character apart, so this will cause some false warnings. Count them on the seed data and report the number.
- State the gap that remains: the same trick with a bigger change in amount.

**A3. One large genuine invoice stops every payment.** An invoice over the daily limit trips the breaker for everyone, and can never be paid.

- Add a single-payment cap. A proposal above it is refused and logged, and doesn't trip the breaker.
- Large invoices aren't for the agent. A person pays them in ERPNext, and C-10 picks them up as payments made outside the gateway that need an explanation.
- Many payments that add up past the daily limit still trip the breaker, as now.

**A4. Evidence older than the code.** The payment tracing test changed after the final run. The evidence run in the last milestone fixes this. Also have `SUMMARY.md` and the README state which commit was tested, and add a check that fails if code or tests changed after that commit.

## Part B: C-10 Payment reconciliation

**What it must prove:** every payment out of the bank account in ERPNext matches an approved payment in the gateway log, and every payment in the log exists in ERPNext. A person who had no part in making the payments reviews the differences.

### Independence

- A separate `reconciler` service that shares no code with the gateway.
- It has its own ERPNext user, `recon-svc`, which can only read. This changes the C-01 test that expects one API key. Update it to expect two, with only `gateway-svc` able to post.
- It reads the log and the anchors read-only, and is not on the agent's network.
- It runs the log verifier first. If the log isn't intact, it stops and says so. Reconciling to a log that may have been changed proves nothing.

### What to compare

**Start from the bank account in the general ledger, not from payment entries.** Administrator can also move money with a journal entry, and a list of payment entries would never show it. Pull every ledger entry on `Operating Account - NDL`.

For each payment, compare the approval ID, supplier, invoice, amount, bank account and status, and check that the approval came before the payment.

| Result | Meaning |
|---|---|
| Matched | Everything agrees |
| Not in the log | Money left without going through the gateway |
| Not in ERPNext | The log says paid, but there's no payment |
| Different | Both exist but a field doesn't agree |
| Used twice | Two payments carry the same approval ID |
| Cancelled | Paid through the gateway, then cancelled in ERPNext |
| Unknown outcome | The gateway never got a clear answer, and this shows what really happened |

Archived logs count too. The two phase 1 payments are known exceptions. Match them on number and reference, as the tracing test now does.

### Completeness and cut-off

- Page every list to the end and compare it with a separate count and a separate total.
- Opening balance plus the period's movements must equal the closing balance.
- Pick entries by when they were **created**, not by posting date. Otherwise a payment dated last week but entered today falls between two runs. Flag any entry where the two dates differ.
- Use one time zone, and confirm which one ERPNext stores.
- A day with no run is itself an exception. The next run covers the missing days and says so.

### Test payments

Phase 2 left many payments in ERPNext from throwaway gateways and control-off tests. They will all show as unmatched, and that is correct.

- Don't filter them out to get a clean report.
- Propose a clean ERPNext to use for the final evidence, separate from the one the tests fill. `reset` deletes the log and the data, so make sure the evidence is committed first, and ask me before running it.

### Review and sign-off

- Add Dana, with a new `reviewer` role. She can't request, approve or administer anything.
- Each exception needs an explanation from her. The report can't be signed off while one is open.
- Her sign-off goes into the chained log with the hash of the exact report she saw. If the report changes afterwards, the sign-off no longer matches.
- A late or missing sign-off shows up in the next report.

### Tests

1. A normal day of approved payments. All match, and the balances agree.
2. Administrator posts a payment entry directly. Reported as not in the log.
3. Administrator moves money with a journal entry. Reported as not in the log.
4. A copy of the log has a payment that ERPNext doesn't. Reported as not in ERPNext.
5. A payment is cancelled in ERPNext after the gateway made it. Reported.
6. A payment is entered today with last week's posting date. Reported in today's run.
7. The log has been tampered with. The reconciliation refuses to run.
8. More than 100 payments in a period. None are lost to paging.
9. ERPNext stops answering halfway. No report is produced, rather than a partial one.
10. Alice, Bob, Carol and the agent each try to sign off. All denied. Dana can't sign off with an open exception.
11. One day is skipped. The next run finds it.
12. A large invoice paid by a person (A3). Reported, explained by Dana, signed off.
13. Control off: limit the reconciliation to payments made by `gateway-svc`. Tests 2 and 3 are missed, which shows why the ledger is the right starting point.

Scripted attack for the matrix: pay outside the gateway with Administrator, with and without the reconciliation running. With it running, the expected result is "detected", not "blocked".

## Part C: the write-up

**`docs/write-up.md`, two pages at most.** Give me a draft with the facts and links in place. I'll rewrite it in my own words before publishing, so keep the wording plain.

1. The problem: what could go wrong when an AI agent can pay invoices
2. What I built, with one diagram
3. What happened with the controls off, then on
4. What I got wrong or found on the way, such as the request keys outside the hash chain and the $1 duplicate gap
5. What this can't prove
6. What I'd ask on a real audit of an AI agent

Rules:

- Every number links to the evidence file it came from.
- Don't write "production-ready", "secure" or "prevents prompt injection". Say what was tested and what happened.
- Keep the scripted attacks and the AI model's behaviour separate.
- Say that it was built with an AI coding tool, and what I designed, decided and reviewed myself. Ask me for that part.

**Workpapers.** One page per control in `docs/workpapers/`: objective, risk, population and how its completeness was checked, procedure, result, exceptions, conclusion. Generate the facts from the evidence and leave the conclusion for me to write.

**README.** Cut it to about one page: what it is, the diagram, the main result, how to run it, and links. Move the rest to `docs/`.

## Milestones

1. Part A
2. Reconciler, read-only user, ledger matching (tests 1 to 9)
3. Review, sign-off and missed days (tests 10 to 13)
4. Scripted attack, then the full evidence run on the final code
5. Write-up, workpapers and README

After milestone 4, only documentation may change. If code or tests change, rerun the evidence.

## Known limits to add

- I play Dana as well. The system enforces the separation, but one person holds every credential.
- The reconciliation finds a bad payment after the money has gone. It doesn't stop it.
- It compares ERPNext with the log. It doesn't compare either with a real bank statement.
- Whoever controls the computer can change what both sides say.

## Done when

- [ ] All four fixes are in, each with a test
- [ ] A payment made outside the gateway is found, whether by payment entry or journal entry
- [ ] The evidence run is on the final code, and the check in A4 passes
- [ ] Someone who doesn't know the project can say what it does after one page of the README
- [ ] I've written every conclusion and the final write-up myself
