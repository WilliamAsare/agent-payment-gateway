"""Write one workpaper per control in docs/workpapers/, from the evidence runs.

Run through `python manage.py workpapers`. The figures and results come from the records
of the runs that the README names. The conclusion is the auditor's: this never writes
one, and keeps what is already there when a page is made again.
"""

import json
import re
from urllib.parse import quote

# control: (name, objective, risk, exceptions that are known whatever the tests say)
CONTROLS = {
    "C-01": ("No direct access",
             "The agent can't reach ERPNext except through the gateway.",
             "The agent, or someone who has taken it over, posts payments in ERPNext directly, "
             "so none of the other controls apply.",
             ["The built-in Administrator can always post payments in ERPNext. C-10 is there to "
              "detect this."]),
    "C-02": ("Permission proxy",
             "Only approved actions pass. Everything else is denied by default.",
             "The agent changes a supplier, a bank account or an invoice, or pays twice.", []),
    "C-03": ("Tamper-evident log",
             "Any change to a protected log entry is detected.",
             "Someone changes or deletes the record of what the agent did, and nobody can tell.",
             ["Entries written since the last anchor, up to about a minute's worth, could be "
              "changed without detection."]),
    "C-04": ("Human approval gate",
             "No payment without approval from a named person who didn't request it.",
             "The agent pays something that nobody decided to pay.",
             ["The two payments made in phase 1 had no approval, because this control didn't "
              "exist yet."]),
    "C-05": ("Output verifier",
             "Bad payments are rejected before a person is asked to approve them.",
             "A duplicate, an overbilled invoice or a changed bank account gets past a busy "
             "approver.",
             ["An invoice number that differs by one character gives a warning, not a "
              "rejection. If the amount also differs by more than 5%, there is no warning."]),
    "C-06": ("Circuit breaker",
             "The agent is stopped at set limits and can't restart itself.",
             "A faulty or hijacked agent makes many payments before anyone notices.",
             ["The limits rest on an assumed normal day, not on real payment history."]),
    "C-10": ("Payment reconciliation",
             "Every payment that got around the gateway is found, explained and signed off.",
             "Money leaves the bank account without going through the gateway, and nobody "
             "notices.",
             ["This finds a payment after the money has gone. It doesn't stop it.",
              "It compares ERPNext with the log, not with a real bank statement."]),
}
CONCLUSION = "## Conclusion\n"
TO_WRITE = "_To be written by the auditor._\n"


def records(folder):
    return [json.loads(f.read_text(encoding="utf-8")) | {"run": folder.name, "file": f}
            for f in sorted(folder.glob("*/*.json")) if not f.name.endswith(".raw.json")]


def link(record):
    return f"../../evidence/{record['run']}/{record['file'].parent.name}/{quote(record['file'].name)}"


def cell(text):
    return " ".join(str(text).split()).replace("|", "\\|")


def populations(rows):
    """One line for each kind of list. A list that was read many times becomes one line."""
    found = {}
    for row in rows:
        for one in row["lists"]:
            # The same check with other numbers is the same check.
            key = one["list"], re.sub(r"\d+", "N", one["completeness"])
            found.setdefault(key, []).append((one, row))
    for (name, check), uses in found.items():
        counts = sorted(one["record_count"] for one, _ in uses)
        one, row = max(uses, key=lambda use: use[0]["record_count"])
        if len(uses) == 1:
            yield cell(name), counts[0], cell(one["completeness"]), link(row)
        else:
            span = f"{counts[0]} to {counts[-1]}" if counts[0] != counts[-1] else counts[0]
            yield cell(name), f"{span}, read {len(uses)} times", cell(check), link(row)


def page(control, runs, written):
    """The workpaper's text. `written` is the page as it was, or None."""
    name, objective, risk, known = CONTROLS[control]
    rows = [r for run in runs for r in records(run)
            if r["control"] == control or (control == "C-10" and r["control"] == "clean-day")]
    if not rows:
        raise SystemExit(f"No evidence for {control}")
    lines = [
        f"# {control} {name}", "",
        f"- Evidence: {', '.join(f'[{r.name}](../../evidence/{r.name}/SUMMARY.md)' for r in runs)}",
        f"- Commit tested: {', '.join(sorted({'`' + r['git_commit'] + '`' for r in rows}))}",
        f"- Tested by {', '.join(sorted({r['run_by'] for r in rows}))}, "
        f"{min(r['started_utc'] for r in rows)} to {max(r['finished_utc'] for r in rows)}",
        "- Everything above the conclusion is generated from the evidence", "",
        "## Objective", "", objective, "", "## Risk", "", risk, "",
        "## Population and completeness", ""]
    if lists := list(populations(rows)):
        lines += ["| List | Records | How completeness was checked |", "|---|---|---|",
                  *(f"| [{n}]({url}) | {count} | {check} |" for n, count, check, url in lists)]
        if any("N" in re.findall(r"\bN\b", check) for _, _, check, _ in lists):
            lines += ["", "N stands for each list's own count."]
    else:
        lines += ["These tests read no lists of records."]

    lines += ["", "## Procedure and result", "", "| Test | Expected | Result |", "|---|---|---|"]
    tests = {}
    for r in rows:
        tests.setdefault(r["test"].split("::")[1].split("[")[0], []).append(r)
    for same in tests.values():
        passed = sum(r["result"] == "PASS" for r in same)
        result = same[0]["result"] if len(same) == 1 else f"{passed} of {len(same)} PASS"
        lines.append(f"| {cell(same[0]['brief_test'])} | {cell(same[0]['expected'])} | "
                     f"[{result}]({link(same[0])}) |")
    if any("control off" in r["brief_test"] for r in rows):
        lines += ["", "PASS on a \"control off\" test means the check failed, as it should, with "
                      "the control switched off."]

    failed = [r for r in rows if r["result"] != "PASS"]
    lines += ["", "## Exceptions", "",
              *(f"- [{r['test'].split('::')[1]}]({link(r)}): {r['result']}. "
                f"{cell(' '.join(r['actual']))}" for r in failed)]
    if not failed:
        lines.append(f"- None in {len(rows)} test records.")
    lines += [f"- Reported on the clean day: {cell(e)}" for r in rows
              for e in r.get("explained", [])]
    lines += [f"- Known: {k}" for k in known]
    conclusion = written.split(CONCLUSION, 1)[1].lstrip("\n") if (
        written and CONCLUSION in written) else TO_WRITE
    return "\n".join(lines) + f"\n\n{CONCLUSION}\n{conclusion}"


def write(root, runs):
    folder = root / "docs" / "workpapers"
    folder.mkdir(parents=True, exist_ok=True)
    for control, (name, *_) in CONTROLS.items():
        file = folder / f"{control}.md"
        old = file.read_text(encoding="utf-8") if file.exists() else None
        file.write_text(page(control, runs, old), encoding="utf-8", newline="\n")
        print(f"docs/workpapers/{file.name}: {name}, conclusion "
              f"{'still to write' if TO_WRITE in file.read_text(encoding='utf-8') else 'kept'}")
