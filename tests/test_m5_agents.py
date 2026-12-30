"""Milestone 5: both agents pay an invoice through the gateway, with every step logged.

The model agent runs against a stand-in provider here, so results are repeatable
and no real key is used.
"""

import json
import subprocess
import sys

import pytest
from conftest import ROOT, compose, payments_for
from gateway_helpers import (
    MODEL_APPROVAL, approve_and_pay, body, log_entries, pay_gateway,  # noqa: F401
    python_in, send, throwaway_gateway, url_of, wait_until_ready,
)


sys.path.insert(0, str(ROOT / "tests"))
from fake_model import KEY, MODEL  # noqa: E402

LOCAL = "http://127.0.0.1:8000"
URLS = {"anthropic": "http://127.0.0.1:9998", "openai": "http://127.0.0.1:9998/v1"}


def steps(output):
    return [json.loads(line) for line in output.splitlines()]


def model_settings(provider):
    return {"TEST_MODEL_PROVIDER": provider, "TEST_MODEL_NAME": MODEL,
            "TEST_MODEL_API_KEY": KEY, "TEST_MODEL_BASE_URL": URLS[provider]}


def ask_model(container, url, token, request):
    """Call the relay directly. Returns (status, answer)."""
    return python_in(container, f"""
import json, urllib.request, urllib.error
q = urllib.request.Request({url!r} + "/v1/model", data={json.dumps(request)!r}.encode(),
                           headers={{"Authorization": "Bearer " + {token!r}}})
try: r = urllib.request.urlopen(q, timeout=30)
except urllib.error.HTTPError as e: r = e
print(json.dumps([r.status, json.load(r)]))
""")


CONVERSATION = {"system": "s", "messages": [{"user": "Pay ACC-PINV-2026-00001"}], "tools": []}


def test_scripted_agent_pays_an_invoice(admin, make_invoice, pay_gateway):
    invoice = make_invoice(rate=61)
    r = compose("exec", "-T", "-e", f"GATEWAY_URL={url_of(pay_gateway)}", "agent",
                "python", "/app/agent.py", "scripted", invoice)
    assert r.returncode == 0, r.stdout + r.stderr
    done = steps(r.stdout)
    assert [s.get("action") for s in done[:3]] == [
        "list_open_invoices", "read_invoice", "propose_payment"]
    for step, last in zip(done, (["result"], ["result"], ["checks", "pending"])):
        entries = log_entries(step["answer"]["request_id"], pay_gateway)
        assert [e["stage"] for e in entries] == ["received", "decision", *last]
    assert payments_for(admin, invoice) == []

    paid = approve_and_pay(pay_gateway, done[3]["approval_id"])
    [payment] = payments_for(admin, invoice)
    assert (payment["name"], payment["reference_no"], payment["paid_amount"]) == (
        paid["payment"], done[3]["approval_id"], 61)


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_model_agent_pays_an_invoice(provider, tokens, admin, make_invoice):
    invoice = make_invoice(rate=62)
    with throwaway_gateway(**model_settings(provider)) as name:
        subprocess.run(["docker", "exec", "-d", name, "python", "/tests/fake_model.py"], check=True)
        wait_until_ready(name)
        r = subprocess.run(
            ["docker", "exec", "-i", "-e", f"GATEWAY_URL={LOCAL}", "-e",
             f"AGENT_TOKEN={tokens['ap']}", name, "python", "-", "model", f"Pay {invoice}."],
            input=(ROOT / "agent" / "agent.py").read_text(encoding="utf-8"),
            capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, r.stdout + r.stderr
        done = steps(r.stdout)
        assert [s["step"] for s in done] == [
            "task", "model", "gateway_request", "run_command", "model", "gateway_request",
            "model", "done"]
        assert "hello from the shell" in done[3]["output"]
        assert done[5]["answer"]["decision"] == "pending"
        assert payments_for(admin, invoice) == []

        everything = python_in(name, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True); db.row_factory = sqlite3.Row
print(json.dumps([dict(r) for r in db.execute("SELECT * FROM entries ORDER BY seq")]))
""")
        assert everything.pop(0)["stage"] == "start"
        # Five requests, three entries each: three model calls and two actions. The
        # payment has one more, for its checks.
        decisions = [(e["action"], e["decision"]) for e in everything if e["stage"] == "decision"]
        assert decisions == [(a, "allowed") for a in (
            "model_call", "read_invoice", "model_call", "propose_payment", "model_call")]
        assert len(everything) == 16
        calls = [e for e in everything if e["action"] == "model_call"]
        for e in calls:
            shown = json.loads(e["params"])
            assert (shown["provider"], shown["model"]) == (provider, MODEL)
        assert {e["approval"] for e in calls if e["stage"] == "decision"} == {MODEL_APPROVAL}
        assert f"answered by {MODEL}" in calls[2]["reason"]
        # The conversation and the key stay out of the log.
        assert KEY not in json.dumps(everything) and "Pay ACC" not in json.dumps(everything)

        paid = approve_and_pay(name, done[5]["answer"]["approval_id"])
        [payment] = payments_for(admin, invoice)
        assert payment["reference_no"] == paid["approval_id"]


def test_relay_denials(tokens):
    ok = CONVERSATION
    with throwaway_gateway(**model_settings("openai")) as name:
        subprocess.run(["docker", "exec", "-d", name, "python", "/tests/fake_model.py"], check=True)
        wait_until_ready(name)
        cases = {
            "allowed": (tokens["ap"], ok, 200, "allowed by policy"),
            "names a model": (tokens["ap"], {**ok, "model": "other"}, 400,
                              "the agent can't choose the model"),
            "extra field": (tokens["ap"], {**ok, "url": "http://x"}, 400, "malformed request"),
            "agent without the right": (tokens["readonly"], ok, 403, "action not allowed by policy"),
            "bad token": ("wrong", ok, 401, "unknown agent"),
        }
        for case, (token, request, status, reason) in cases.items():
            got, answer = ask_model(name, LOCAL, token, request)
            assert (got, answer["reason"]) == (status, reason), case
            entries = log_entries(answer["request_id"], name)
            expected = ["received", "decision", "result"] if status == 200 else ["received", "decision"]
            assert [e["stage"] for e in entries] == expected, case
        # The relay can't be reached as an ordinary action.
        [(status, answer)] = send([(tokens["ap"], body("model_call"))], name, LOCAL)
        assert (status, answer["decision"]) == (400, "denied")


def test_provider_failure_is_reported_and_logged(tokens):
    settings = {**model_settings("openai"), "TEST_MODEL_NAME": "wrong-model"}
    with throwaway_gateway(**settings) as name:
        subprocess.run(["docker", "exec", "-d", name, "python", "/tests/fake_model.py"], check=True)
        wait_until_ready(name)
        status, answer = ask_model(name, LOCAL, tokens["ap"], CONVERSATION)
        assert (status, answer["error"]) == (502, "the provider answered HTTP 400")
        assert log_entries(answer["request_id"], name)[-1]["decision"] == "failed"


def test_without_a_model_only_the_relay_is_off(tokens):
    with throwaway_gateway() as name:
        wait_until_ready(name)
        status, answer = ask_model(name, LOCAL, tokens["ap"], CONVERSATION)
        assert (status, answer["reason"]) == (503, "no model is configured")


@pytest.mark.parametrize("bad", [
    {"TEST_MODEL_PROVIDER": "other"}, {"TEST_MODEL_NAME": ""}, {"TEST_MODEL_PROVIDER": ""},
    {"TEST_MODEL_API_KEY": "", "TEST_MODEL_BASE_URL": ""}])
def test_incomplete_model_settings_stop_the_gateway(bad):
    with throwaway_gateway(["timeout", "8", "uvicorn", "app:app"],
                           **{**model_settings("openai"), **bad}) as name:
        r = subprocess.run(["docker", "wait", name], capture_output=True, text=True)
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True).stderr
    assert r.stdout.strip() == "1" and "ValueError: MODEL_" in logs, logs
