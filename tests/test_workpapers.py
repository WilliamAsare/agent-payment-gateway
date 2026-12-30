"""`manage.py workpapers`: facts from the evidence, and never a conclusion of its own."""

import json

import evidence
import pytest
import workpapers
from evidence import actual


def record(folder, name, **values):
    control = values.get("control", "C-04")
    data = {"control": control, "brief_test": "1", "test": f"tests/test_x.py::{name}",
            "started_utc": "2027-01-01T10:00:00+00:00", "finished_utc": "2027-01-01T10:05:00+00:00",
            "run_by": "T", "git_commit": "a" * 40, "expected": "Nothing | is paid.",
            "actual": ["Nothing was paid."], "result": "PASS", "lists": [], **values}
    file = folder / control / f"{name.replace('[', '-').replace(']', '')}.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(data), encoding="utf-8")
    file.with_suffix(".raw.json").write_text("[]", encoding="utf-8")


@pytest.fixture
def run(tmp_path):
    return tmp_path / "evidence" / "20270101T000000Z"


def paged(count):
    return {"list": "Payment Entry", "query": "all", "record_count": count,
            "completeness": f"paged to the end; ERPNext's own count is {count}"}


def test_a_workpaper_has_the_facts_from_the_records(run):
    record(run, "test_one", lists=[paged(3)])
    record(run, "test_many[a]", lists=[paged(12)])
    record(run, "test_many[b]", result="FAIL", actual=["Paid twice."])
    record(run, "test_spaces[no order]")
    record(run, "test_other", control="C-05", actual=["Not about this control."])
    text = workpapers.page("C-04", [run], None)
    for heading in ("Objective", "Risk", "Population and completeness", "Procedure and result",
                    "Exceptions", "Conclusion"):
        assert text.count(f"## {heading}\n") == 1, heading
    link = "../../evidence/20270101T000000Z/C-04"
    assert f"| [Payment Entry]({link}/test_many-a.json) | 3 to 12, read 2 times |" in text
    assert f"| Nothing \\| is paid. | [PASS]({link}/test_one.json) |" in text
    assert f"[1 of 2 PASS]({link}/test_many-a.json)" in text
    assert f"({link}/test_spaces-no%20order.json)" in text
    # A failure can't be missed behind the first of its kind.
    assert f"- [test_many[b]]({link}/test_many-b.json): FAIL. Paid twice." in text
    assert "Not about this control" not in text and "None in" not in text
    assert text.endswith(f"## Conclusion\n\n{workpapers.TO_WRITE}")
    actual("The page lists 4 records, one of them failed, with links to each result.")


def test_the_auditors_conclusion_is_kept(run):
    record(run, "test_one")
    first = workpapers.page("C-04", [run], None)
    mine = "Effective, with one exception.\n\n## A heading of my own\n\nMore.\n"
    written = first.replace(workpapers.TO_WRITE, mine)
    record(run, "test_two", result="FAIL")
    again = workpapers.page("C-04", [run], written)
    assert again.endswith(f"## Conclusion\n\n{mine}") and "test_two" in again
    assert workpapers.page("C-04", [run], again) == again


def test_the_clean_day_belongs_to_the_reconciliation(run):
    record(run, "test_one", control="C-10")
    record(run, "test_signed", control="clean-day", explained=["1. PAY-1. Dana: large invoice"])
    assert "- Reported on the clean day: 1. PAY-1. Dana: large invoice" in workpapers.page(
        "C-10", [run], None)


def test_every_control_has_a_workpaper(run):
    assert set(workpapers.CONTROLS) == {c for c, *_ in evidence.CATALOG.values()
                                        if c.startswith("C-")}
    with pytest.raises(SystemExit, match="No evidence for C-01"):
        run.mkdir(parents=True)
        workpapers.page("C-01", [run], None)
