# Known limits

What this project doesn't do, or can't prove.

- Entries written since the last anchor, up to about a minute's worth, could be
  changed without detection. A test demonstrates this. The time is longer if the
  anchor can't reach the gateway; it retries every 5 seconds. If the computer sleeps,
  the gateway and the anchor both stop until it wakes.
- Whoever controls the computer controls everything on it, including both the log and
  the anchor. In real use the anchor would sit in a separately owned system.
- The two payments made in phase 1 (`ACC-PAY-2026-00029` and `ACC-PAY-2026-00093`
  on the author's system) had no human approval, which didn't exist yet.
- I play Alice, Bob, Carol and Dana. The system enforces the separation, but one person
  holds every credential, in one `.env` file on one computer.
- The gateway re-checks ERPNext and then pays, in two calls. A change in the moment
  between them wouldn't be noticed.
- The baseline is only as good as Carol's review. If a bank account was already wrong
  when she approved it, the check agrees with the wrong account.
- The purchase order comes from ERPNext too. Someone who can create both a false order
  and a matching invoice there gets past the amount check.
- `archive-log` starts a new log, so the totals start again and a tripped breaker is
  cleared. It has to be run on the computer itself, and the new log names the old one.
- The 24 hours depend on the computer's clock.
- An approver can still approve a bad payment. The gate proves someone decided, not that
  they decided well.
- An invoice number that differs by one character gives a warning, not a rejection,
  because real invoice numbers often do. It is up to the approver to act on it. If the
  amount was also changed by more than 5%, there is no warning at all.
- Payments above the single-payment cap are made in ERPNext, outside the gateway. The
  reconciliation reports them afterwards, and Dana has to explain them.
- Dana can write a poor explanation. The sign-off proves that she gave one, not that it is
  right.
- Nothing runs the reconciliation by itself. A missed day shows only in the next report.
- A report that is changed after it was made and before Dana signs isn't noticed, because
  the log first hears of a report from her.
- The reconciliation finds a bad payment after the money has gone. It doesn't stop it.
- It covers one bank account, and compares ERPNext with the log, not with a real bank
  statement. Whoever controls the computer can change what both sides say.
- The log keeps only a keyed hash of an account number. The reconciler doesn't get the key,
  so it compares the account's name and last four digits, and can't see a change to the
  other digits.
- The limits rest on an assumed normal day, not on real payment history.
- This is a demonstration and isn't production software.
