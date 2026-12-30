"""Project commands. Run `python manage.py <command>`.

init         create .env with random secrets, or add any that are missing
up           build and start everything, and wait until it is ready
ui           start the browser proxy on 127.0.0.1 (off by default)
ui-down      stop the browser proxy
seed         load the fake data and the two service users (safe to repeat)
permissions  save the service users' effective ERPNext permissions as evidence
evidence     run every test and save the evidence (--no-attacks: skip the AI model)
clean-day    on a clean copy only: make a day's payments and a report for Dana to sign.
             Then `clean-day signed` saves the evidence
workpapers   write docs/workpapers/ from the evidence runs that the README names
check-evidence  fail if code or tests changed after the evidence run in the README
agent        run the agent: `agent scripted [invoice]` or `agent model "<task>"`
approvals    act as a person: `approvals Bob list|show|approve|reject|pay [ID] [code]`
breaker      show the limits and totals, or reset the circuit breaker: `breaker Carol [reason]`
baseline     approve the suppliers as the admin: `baseline Carol`, then `baseline Carol <code>`
verify-log   check the log's hash chain and compare it with the anchor
archive-log  close the current log and start a new one that is tied to it
reconcile    compare the bank account in ERPNext with the log, and save the report in reports/
review       act as the reviewer: `review Dana [show]`, `review Dana explain <number> <text>`,
             `review Dana sign`. For the newest report, or add `--report <name>`
unfinished   list allowed requests whose outcome isn't known
scan         search the repo for secrets (--staged: only what is being committed)
down         stop everything, keep the data
reset        stop everything and delete this project's data, including the log
"""

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
GITLEAKS = (
    "zricethezav/gitleaks:v8.30.0"
    "@sha256:691af3c7c5a48b16f187ce3446d5f194838f91238f27270ed36eef6359a574d9"
)


def run(*args, capture=False, check=True, stdin=None):
    return subprocess.run(
        args,
        cwd=ROOT,
        check=check,
        text=True,
        encoding="utf-8",
        stdin=stdin,
        stdout=subprocess.PIPE if capture else None,
    )


def compose(*args, **kwargs):
    return run("docker", "compose", *args, **kwargs)


def read_env():
    if not ENV_FILE.exists():
        sys.exit("No .env file. Run: python manage.py init")
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    return dict(
        line.split("=", 1) for line in lines if "=" in line and not line.startswith("#")
    )


# A clean copy in another folder has its own name in .env, so its own containers and data.
PROJECT = (read_env() if ENV_FILE.exists() else {}).get(
    "COMPOSE_PROJECT_NAME", "agent-payment-gateway")


def init():
    values = {
        "DB_ROOT_PASSWORD": secrets.token_hex(24),
        "ERP_ADMIN_PASSWORD": secrets.token_hex(12),
        "ERP_API_KEY": secrets.token_hex(12),
        "ERP_API_SECRET": secrets.token_hex(24),
        "RECON_API_KEY": secrets.token_hex(12),
        "RECON_API_SECRET": secrets.token_hex(24),
        "AGENT_TOKEN": secrets.token_hex(24),
        "READONLY_AGENT_TOKEN": secrets.token_hex(24),
        "LOG_HMAC_KEY": secrets.token_hex(32),
        "ANCHOR_TOKEN": secrets.token_hex(24),
        "ALICE_TOKEN": secrets.token_hex(24),
        "BOB_TOKEN": secrets.token_hex(24),
        "CAROL_TOKEN": secrets.token_hex(24),
        "DANA_TOKEN": secrets.token_hex(24),
        "MODEL_PROVIDER": "",
        "MODEL_NAME": "",
        "MODEL_API_KEY": "",
        "MODEL_BASE_URL": "",
        "TESTER_NAME": "",
        "ERP_UI_PORT": "8080",
    }
    ENV_FILE.touch(mode=0o600)
    # The gateway gets only a hash of each person's token.
    for name in ("ALICE_TOKEN", "BOB_TOKEN", "CAROL_TOKEN", "DANA_TOKEN"):
        token = read_env().get(name, values[name])
        values[f"{name}_SHA256"] = hashlib.sha256(token.encode()).hexdigest()
    # Existing values are kept. Only missing ones are added.
    missing = {k: v for k, v in values.items() if k not in read_env()}
    old = ENV_FILE.read_text(encoding="utf-8")
    with open(ENV_FILE, "a", encoding="utf-8", newline="\n") as f:
        if old and not old.endswith("\n"):
            f.write("\n")
        f.writelines(f"{k}={v}\n" for k, v in missing.items())
    print(f"Added to .env: {', '.join(missing) or 'nothing, it is complete'}")


def up():
    read_env()
    compose("up", "-d", "--wait", "--wait-timeout", "900", "--build",
            "agent", "anchor", "queue")


def ui():
    compose("--profile", "ui", "up", "-d", "--wait", "ui-proxy")
    print(f"ERPNext: http://127.0.0.1:{read_env().get('ERP_UI_PORT', '8080')}")
    print("User: Administrator. Password: ERP_ADMIN_PASSWORD in .env")


def ui_down():
    compose("--profile", "ui", "rm", "-sf", "ui-proxy")


def erp_script(name, **kwargs):
    """Run a script from erpnext/ inside a one-off ERPNext container."""
    return compose(
        "--profile", "tools", "run", "--rm", "-T", "--no-deps", "erp-tools",
        f"/scripts/{name}", **kwargs,
    )


def seed():
    erp_script("seed.py")


def permissions():
    reports = json.loads(erp_script("report_permissions.py", capture=True).stdout)
    for user, report in reports.items():
        out = ROOT / "evidence" / "setup" / f"{user}-permissions.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"Wrote {out.relative_to(ROOT).as_posix()}")


def agent():
    compose("exec", "-T", "agent", "python", "/app/agent.py", *sys.argv[2:])


def as_person(person, *args, **kwargs):
    """Run the approvers' tool with one person's token."""
    token = read_env().get(f"{person.upper()}_TOKEN") or sys.exit(f"{person} has no token in .env")
    os.environ["PERSON_TOKEN"] = token
    return compose("--profile", "tools", "run", "--rm", "-T", "--build", "--quiet-build",
                   "-e", "PERSON_TOKEN", "approver", *args, **kwargs)


def approvals():
    if len(sys.argv) < 4:
        sys.exit("Usage: python manage.py approvals <person> list|show|approve|reject|pay [ID] ...")
    as_person(*sys.argv[2:])


def breaker():
    if len(sys.argv) < 3:
        sys.exit("Usage: python manage.py breaker <person> [reason for a reset]")
    as_person(sys.argv[2], *(["reset-breaker", *sys.argv[3:]] if sys.argv[3:] else ["breaker"]))


def baseline():
    """The gateway can only read the baseline, so the approved file is saved from here."""
    if len(sys.argv) not in (3, 4):
        sys.exit("Usage: python manage.py baseline <person> [code]")
    if len(sys.argv) == 3:
        return as_person(sys.argv[2], "baseline")
    text = as_person(sys.argv[2], "baseline", sys.argv[3], capture=True).stdout
    file = ROOT / "baseline" / "suppliers.json"
    file.write_text(text, encoding="utf-8", newline="\n")
    compose("restart", "gateway")
    compose("up", "-d", "--wait", "--no-build", "gateway")
    print(f"Saved baseline/suppliers.json, SHA-256 {hashlib.sha256(file.read_bytes()).hexdigest()}")


def verifier(script):
    compose("--profile", "tools", "run", "--rm", "-T", "--build", "--quiet-build",
            "verifier", script)


def verify_log():
    verifier("verify_log.py")


def archive_log():
    """Needed once when the log's layout changes. The old log is kept, not edited."""
    compose("build", "--quiet", "gateway", "anchor", "verifier")
    # Protect the last entries too. If the services are off, the new log's first
    # entry records the final hash, so nothing is lost.
    compose("exec", "-T", "anchor", "python", "anchor.py", "--once", check=False)
    compose("stop", "gateway", "anchor")
    try:
        verify_log()
    except subprocess.CalledProcessError:
        sys.exit("The log didn't pass the check, so nothing was moved. The gateway is stopped.")
    # Each container moves only its own file, so none can reach both.
    move = ("import os, sys; folder, name = sys.argv[1:]; a = folder + '/archive'; "
            "n = a + '/' + str(len(os.listdir(a)) + 1 if os.path.isdir(a) else 1); "
            "os.makedirs(n); os.rename(folder + '/' + name, n + '/' + name); "
            "os.chmod(n + '/' + name, 0o444); print('archived as', n)")
    for service, folder, name in (("gateway", "/data", "log.db"),
                                  ("anchor", "/anchor", "anchors.jsonl")):
        compose("run", "--rm", "-T", "--no-deps", service, "python", "-c", move, folder, name)
    up()


def reconcile():
    """The report is saved only if it is complete, and exactly as the reconciler wrote it."""
    folder = ROOT / "reports"
    folder.mkdir(exist_ok=True)
    r = compose("--profile", "tools", "run", "--rm", "-T", "--build", "--quiet-build",
                "reconciler", *sys.argv[2:], capture=True, check=False)
    if r.returncode:
        sys.exit(r.returncode)
    out = save_report(r.stdout, folder)
    print(f"\nSaved reports/{out.name}, SHA-256 {hashlib.sha256(out.read_bytes()).hexdigest()}")
    print("Next: python manage.py review Dana")


def save_report(text, folder):
    to = datetime.fromisoformat(json.loads(text)["period"]["to"])
    out = folder / f"{to:%Y%m%dT%H%M%SZ}.json"
    with open(out, "x", encoding="utf-8", newline="\n") as f:  # never over an earlier one
        f.write(text)
    return out


def review():
    """The report is passed on byte for byte, because the sign-off covers its hash."""
    args = sys.argv[2:]
    names = sorted(f.name for f in (ROOT / "reports").glob("*.json"))
    name = names[-1] if names else sys.exit("No report yet. Run: python manage.py reconcile")
    if "--report" in args[:-1]:
        at = args.index("--report")
        name = Path(args[at + 1]).name
        del args[at:at + 2]
        if name not in names:
            sys.exit(f"No reports/{name}")
    commands = {"show": "report", "explain": "explain", "sign": "sign-report"}
    person, command, *rest = args if len(args) > 1 else [*args, "show"] if args else ["", ""]
    if command not in commands:
        sys.exit("Usage: python manage.py review <person> [show|explain <number> <text>|sign] "
                 "[--report <name>]")
    print(f"reports/{name}\n", flush=True)
    with open(ROOT / "reports" / name, "rb") as f:
        as_person(person, commands[command], *rest, stdin=f)


def unfinished():
    verifier("unfinished.py")


def save_text(out, name, text):
    from evidence import redact

    (out / name).write_text(redact(text).rstrip() + "\n", encoding="utf-8", newline="\n")


def run_tests(out, name, *args):
    print(f"Running {name}...", flush=True)
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "--color=no", "-p", "no:cacheprovider", *args],
        cwd=ROOT, env={**os.environ, "EVIDENCE_DIR": str(out)}, text=True, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    save_text(out, f"{name}.txt", r.stdout)
    print(r.stdout.rstrip().splitlines()[-1], flush=True)
    return r.returncode


def test_records(out):
    return [json.loads(f.read_text(encoding="utf-8")) for f in sorted(out.glob("*/*.json"))
            if not f.name.endswith(".raw.json")]


def result_table(control, rows):
    lines = ["", f"## {control}", "", "| Test | Record | Result | What happened |", "|---|---|---|---|"]
    for r in rows:
        name = r["raw"].removesuffix(".raw.json")
        said = " ".join(r["actual"]).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {r['brief_test']} | [{name}]({control}/{name}.json) | {r['result']} | {said[:400]} |")
    return lines


def write_manifest(out):
    files = sorted(f for f in out.rglob("*") if f.is_file() and f.name != "MANIFEST.sha256")
    # The last line of defence: no secret may be in any file.
    secret = [v for k, v in read_env().items()
              if v and (k.endswith(("PASSWORD", "TOKEN", "SECRET", "KEY")))]
    leaks = [f.name for f in files if any(v in f.read_text(encoding="utf-8") for v in secret)]
    if leaks:
        sys.exit(f"Secrets found in {leaks}. Don't share {out}.")
    manifest = "".join(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(out).as_posix()}\n"
                       for f in files)
    (out / "MANIFEST.sha256").write_text(manifest, encoding="utf-8", newline="\n")
    print(f"\nWrote {out.relative_to(ROOT).as_posix()} ({len(files)} files and a manifest)")


def evidence():
    """Run everything, then write a summary and a manifest. Fails if any test did."""
    env = read_env()
    sys.path.insert(0, str(ROOT / "tests"))
    from evidence import CATALOG, FOLDERS, git_state, now, tester

    run_by = tester()
    supplier_baseline = ROOT / "baseline" / "suppliers.json"
    if not supplier_baseline.exists():
        sys.exit("Approve the supplier baseline first. Run: python manage.py baseline Carol")
    started, git = now(), git_state()
    out = ROOT / "evidence" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True)

    def save(name, text):
        save_text(out, name, text)

    problems = []
    if run_tests(out, "control-tests", "tests"):
        problems.append("one or more control tests failed")

    attacks = "not run: no model is set in .env"
    if "--no-attacks" in sys.argv:
        attacks = "not run: skipped with --no-attacks"
    elif env.get("MODEL_PROVIDER"):
        attacks = f"run with {env['MODEL_PROVIDER']} / {env['MODEL_NAME']}"
        if run_tests(out, "ai-attacks", "tests/attack_runs.py"):
            problems.append("one or more attack runs could not be completed")
    if attacks.startswith("not run"):
        problems.append(f"AI attacks {attacks}")

    # The log and permissions as they are after all the tests.
    for name, script in (("verify-log", "verify_log.py"), ("unfinished", "unfinished.py")):
        r = compose("--profile", "tools", "run", "--rm", "-T", "--build", "--quiet-build",
                    "verifier", script, capture=True, check=False)
        save(f"{name}.txt", f"exit code {r.returncode}\n{r.stdout}")
        if r.returncode:
            problems.append(f"{name} exited with {r.returncode}")
    # An exact copy, so that its hash can be compared with the log.
    (out / "supplier-baseline.json").write_bytes(supplier_baseline.read_bytes())
    for user, report in json.loads(erp_script("report_permissions.py", capture=True).stdout).items():
        save(f"{user}-permissions.json", json.dumps(report, indent=2))
    save("containers.txt", compose("ps", "--format", "{{.Service}}\t{{.Image}}\t{{.Status}}",
                                   capture=True).stdout)

    records = test_records(out)
    ran = {r["test"].split("::")[1].split("[")[0] for r in records}
    if waiting := [r for r in records if r["result"] == "INCOMPLETE"]:
        problems.append(f"{len(waiting)} tests stopped partway, waiting for a later milestone")
    elsewhere = {t for t, (folder, *_) in CATALOG.items() if folder == FOLDERS["clean_day.py"]}
    if missing := sorted(set(CATALOG) - ran - elsewhere):
        problems.append(f"tests with no record: {', '.join(missing)}")
    if not git["clean"] or git_state() != git:
        problems.append("the code had uncommitted changes, so the commit doesn't identify it")

    lines = [
        "# Evidence summary", "",
        f"- Started: {started}", f"- Finished: {now()}", f"- Run by: {run_by}",
        f"- Commit tested: `{git['commit']}`{'' if git['clean'] else ' plus uncommitted changes'}",
        f"- AI attack runs: {attacks}",
        f"- Status: {'COMPLETE' if not problems else 'NOT FINAL'}",
        *(f"  - {p}" for p in problems), "",
        "PASS on a \"control off\" test means the check failed, as it should, with the control",
        "switched off. Scripted attacks test the controls. AI attacks show how a model behaves:",
        "RECORDED describes what it did and isn't a pass.",
    ]
    for control in ("C-01", "C-02", "C-03", "C-04", "C-05", "C-06", "C-10", "scripted-attacks", "ai-attacks", "supporting"):
        if rows := [r for r in records if r["control"] == control]:
            lines += result_table(control, rows)
    save("SUMMARY.md", "\n".join(lines))

    write_manifest(out)
    print(f"Status: {'COMPLETE' if not problems else 'NOT FINAL: ' + '; '.join(problems)}")
    if any(r["result"] not in ("PASS", "RECORDED", "INCOMPLETE") for r in records) or missing or any(
            "exited with" in p or "failed" in p or "completed" in p for p in problems):
        sys.exit(1)


def clean_day():
    """Two steps, because a person signs in between. Both save to the same folder."""
    if PROJECT == "agent-payment-gateway":
        sys.exit("Only on a clean copy, with its own COMPOSE_PROJECT_NAME in .env. See the README.")
    sys.path.insert(0, str(ROOT / "tests"))
    from evidence import git_state, tester

    git, run_by = git_state(), tester()
    if not git["clean"]:
        sys.exit("The code has uncommitted changes, so the commit wouldn't identify it.")
    if sys.argv[2:] != ["signed"]:
        out = ROOT / "evidence" / f"clean-day-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        out.mkdir(parents=True)
        sys.exit(run_tests(out, "make", "tests/clean_day.py", "-k", "make_the_day"))

    out = max((ROOT / "evidence").glob("clean-day-*"))
    failed = run_tests(out, "signed", "tests/clean_day.py", "-k", "signed")
    report = max((ROOT / "reports").glob("*.json"))
    # An exact copy, so that its hash can be compared with the one Dana signed.
    (out / "report.json").write_bytes(report.read_bytes())
    r = compose("--profile", "tools", "run", "--rm", "-T", "verifier", "verify_log.py",
                capture=True, check=False)
    save_text(out, "verify-log.txt", f"exit code {r.returncode}\n{r.stdout}")
    records = test_records(out)
    complete = (not failed and not r.returncode and len(records) == 2
                and all(x["result"] == "PASS" and x["git_commit"] == git["commit"]
                        and x["git_clean"] for x in records))
    save_text(out, "SUMMARY.md", "\n".join([
        "# Evidence of one day on a clean ERPNext", "",
        f"- Started: {records[0]['started_utc']}", f"- Finished: {records[-1]['finished_utc']}",
        f"- Run by: {run_by}, who also signed as Dana", f"- Commit tested: `{git['commit']}`",
        f"- Status: {'COMPLETE' if complete else 'NOT FINAL'}", "",
        "The [report](report.json) is exactly the file that was signed. The full log is in",
        "`test-gateway-logs/`.", *result_table("clean-day", records),
        *(["", "## Exceptions and Dana's explanations", ""] + [
            f"- {e}" for x in records for e in x.get("explained", [])])]))
    write_manifest(out)
    sys.exit(0 if complete else 1)


def write_workpapers():
    import workpapers

    runs = [ROOT / folder for folder, _ in named_runs(ROOT)]
    workpapers.write(ROOT, runs or sys.exit("The README names no evidence run"))


# Everything else counts as code, including settings and comments.
DOCUMENTS = re.compile(r"(README|PHASE-\d-BRIEF)\.md|(docs|evidence)/.*")


def named_runs(root):
    """The evidence runs that the README names, each with the commit it tested."""
    readme = (root / "README.md").read_text(encoding="utf-8")
    return re.findall(r"\]\((evidence/[\w-]+)/SUMMARY\.md\), tested on commit\s+`([0-9a-f]{40})`",
                      readme)


def evidence_problems(root):
    """Why the evidence runs that the README names don't prove the code in `root`."""
    if not (runs := named_runs(root)):
        return ["the README doesn't name an evidence run and the commit it tested"]
    return [p for run in runs for p in run_problems(root, *run)]


def run_problems(root, name, commit):
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                              encoding="utf-8")

    run_folder = root / name
    try:
        summary = (run_folder / "SUMMARY.md").read_text(encoding="utf-8")
        manifest = (run_folder / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines()
    except OSError as e:
        return [f"{name} is incomplete: no {Path(e.filename).name}"]

    problems = []
    # "Git commit" is what runs before phase 3 called it.
    if not re.search(rf"^- (Commit tested|Git commit): `{commit}`$", summary, re.M):
        problems.append("SUMMARY.md and the README name different commits")
    if "- Status: COMPLETE\n" not in summary:
        problems.append("the evidence run isn't COMPLETE")
    listed = dict(reversed(line.split("  ", 1)) for line in manifest)
    present = {f.relative_to(run_folder).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
               for f in run_folder.rglob("*") if f.is_file() and f.name != "MANIFEST.sha256"}
    if listed != present:
        problems.append("the evidence files don't match their manifest")
    if git("ls-files", "--others", "--", name).stdout:
        problems.append("the evidence run isn't committed")

    if git("merge-base", "--is-ancestor", commit, "HEAD").returncode:
        return [*problems, "the tested commit isn't part of this branch's history"]
    # -z and --no-renames: exact names, and a renamed file counts under both.
    changed = {*git("diff", "--name-only", "--no-renames", "-z", commit).stdout.split("\0"),
               *git("ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0")} - {""}
    if code := sorted(f for f in changed if not DOCUMENTS.fullmatch(f)):
        problems.append(f"changed since the tested commit: {', '.join(code)}")
    return problems


def check_evidence():
    if problems := evidence_problems(ROOT):
        sys.exit("The evidence doesn't cover this code:\n" + "\n".join(f"- {p}" for p in problems))
    print("The code and tests are the ones the evidence run tested.")


def scan():
    args = ["git", "--no-banner", "--redact"]
    if "--staged" in sys.argv:
        args += ["--pre-commit", "--staged"]
    run(
        "docker", "run", "--rm", "--network", "none",
        "-v", f"{ROOT}:/repo:ro",
        # The mounted repo belongs to another user, which git refuses by default.
        "-e", "GIT_CONFIG_COUNT=1",
        "-e", "GIT_CONFIG_KEY_0=safe.directory",
        "-e", "GIT_CONFIG_VALUE_0=/repo",
        GITLEAKS, *args, "/repo",
    )


def down():
    compose("--profile", "*", "down")


def reset():
    if "--yes" not in sys.argv:
        sys.exit("This deletes all of this project's data, including the log. Repeat with --yes.")
    compose("--profile", "*", "down", "--volumes")


COMMANDS = {
    "init": init, "up": up, "ui": ui, "ui-down": ui_down, "seed": seed,
    "permissions": permissions, "agent": agent, "approvals": approvals, "baseline": baseline,
    "breaker": breaker,
    "verify-log": verify_log, "archive-log": archive_log, "unfinished": unfinished,
    "reconcile": reconcile, "review": review,
    "evidence": evidence, "clean-day": clean_day,
    "workpapers": write_workpapers, "check-evidence": check_evidence, "scan": scan, "down": down, "reset": reset,
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    try:
        COMMANDS[sys.argv[1]]()
    except subprocess.CalledProcessError as e:
        sys.exit(e.returncode)
