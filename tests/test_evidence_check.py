"""`manage.py check-evidence`: the published evidence has to be about the current code."""

import hashlib
import shutil
import subprocess

import manage
import pytest
from evidence import actual

RUN = "evidence/20270101T000000Z"


@pytest.fixture
def repo(tmp_path):
    """A small repository with some code, a test, and an evidence run on them."""
    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                               *args], cwd=tmp_path, check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(name, text):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def commit():
        git("add", "-A")
        git("commit", "-qm", "x")

    git("init", "-q")
    git("config", "core.autocrlf", "false")
    write("gateway/app.py", "code\n")
    write("tests/test_app.py", "test\n")
    commit()
    tested = git("rev-parse", "HEAD")
    summary = f"# Evidence\n\n- Commit tested: `{tested}`\n- Status: COMPLETE\n"
    write(f"{RUN}/SUMMARY.md", summary)
    write(f"{RUN}/MANIFEST.sha256", f"{hashlib.sha256(summary.encode()).hexdigest()}  SUMMARY.md\n")
    write("README.md", f"The [run]({RUN}/SUMMARY.md), tested on commit `{tested}`, passed.\n")
    commit()
    return tmp_path, write, commit, git


def test_documents_may_change_after_the_evidence_run(repo):
    root, write, commit, _ = repo
    assert manage.evidence_problems(root) == []
    write("docs/write-up.md", "words\n")
    write("PHASE-3-BRIEF.md", "plan\n")
    write("README.md", (root / "README.md").read_text(encoding="utf-8") + "More words.\n")
    assert manage.evidence_problems(root) == []
    commit()
    assert manage.evidence_problems(root) == []


def test_changed_code_or_tests_need_a_new_evidence_run(repo):
    root, write, commit, git = repo
    clean = git("rev-parse", "HEAD")
    changes = {
        "code": lambda: write("gateway/app.py", "other code\n"),
        "a test": lambda: write("tests/test_app.py", "weaker test\n"),
        "a setting": lambda: write("policy/limits.yaml", "amount: 1\n"),
        "a deleted test": lambda: (root / "tests/test_app.py").unlink(),
        "code renamed to a document": lambda: (
            (root / "docs").mkdir(), shutil.move(root / "gateway/app.py", root / "docs/app.md")),
    }
    for name, change in changes.items():
        change()
        for state in ("uncommitted", "committed"):
            if state == "committed":
                commit()
            [problem] = manage.evidence_problems(root)
            print(f"{name}, {state}: {problem}")
            assert problem.startswith("changed since the tested commit: ")
        git("reset", "-q", "--hard", clean)
        assert manage.evidence_problems(root) == []
    actual(f"{len(changes)} kinds of change, each uncommitted and committed: all {2 * len(changes)} "
           "were reported.")


def test_every_run_that_the_readme_names_is_checked(repo):
    root, write, commit, git = repo
    second = RUN.replace("/", "/clean-day-")
    readme = (root / "README.md").read_text(encoding="utf-8")
    for name in ("SUMMARY.md", "MANIFEST.sha256"):
        write(f"{second}/{name}", (root / RUN / name).read_text(encoding="utf-8"))
    write("README.md", readme + readme.replace(RUN, second))
    commit()
    assert [r for r, _ in manage.named_runs(root)] == [RUN, second]
    assert manage.evidence_problems(root) == []
    write(f"{second}/SUMMARY.md", "changed\n")
    commit()
    assert "the evidence files don't match their manifest" in manage.evidence_problems(root)


def test_evidence_that_does_not_support_the_readme(repo):
    root, write, commit, git = repo
    readme = (root / "README.md").read_text(encoding="utf-8")
    summary = (root / RUN / "SUMMARY.md").read_text(encoding="utf-8")
    clean = git("rev-parse", "HEAD")
    cases = {
        "the README doesn't name": ("README.md", "No evidence.\n"),
        "different commits": ("README.md", readme.replace(readme.split("`")[1], clean)),
        "isn't COMPLETE": (f"{RUN}/SUMMARY.md", summary.replace("COMPLETE", "NOT FINAL")),
        "don't match their manifest": (f"{RUN}/extra.json", "{}\n"),
        "is incomplete": (f"{RUN}/MANIFEST.sha256", None),
    }
    for expected, (name, text) in cases.items():
        (root / name).unlink() if text is None else write(name, text)
        commit()
        problems = manage.evidence_problems(root)
        print(problems)
        assert any(expected in p for p in problems), (expected, problems)
        git("reset", "-q", "--hard", clean)
    write(".gitignore", "evidence/\n")
    git("rm", "-rq", "--cached", RUN)
    commit()
    assert "the evidence run isn't committed" in manage.evidence_problems(root)
