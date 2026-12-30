"""Agent payment gateway: the agent's only route to ERPNext.

Every request is identified, logged, checked against the policy, logged again,
and only then carried out. If the log can't be written, nothing happens.
"""

import hashlib
import hmac
import json
import os
import re
import sqlite3
import uuid

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from actions import ACTIONS, PROPOSE, STATUS
from approvals import Approvals, PersonRequest
from baseline import Baseline
from erp import Erp, ErpRefused, ErpUnknown
from limits import Limits
from log_store import LogStore
from model import ModelError, ModelRelay, ModelRequest
from policy import Policy
from review import ReviewRequest, Reviews

MAX_BODY = 16 * 1024
MAX_MODEL_BODY = 1024 * 1024  # a whole conversation
MAX_REVIEW_BODY = 4 * 1024 * 1024  # a whole reconciliation report
MODEL_CALL = "model_call"  # the policy name for using the model relay
UNIDENTIFIED = "unidentified"

env = os.environ
# Any problem with the policy stops the gateway from starting.
baseline = Baseline(env["BASELINE_FILE"])
limits = Limits(env["LIMITS_FILE"])
policy = Policy(env["POLICY_FILE"], [*ACTIONS, MODEL_CALL])
AGENT_TOKENS = {"ap-agent": env["AGENT_TOKEN"], "ap-readonly": env["READONLY_AGENT_TOKEN"]}
# Only hashes of people's tokens are here, so the gateway can't act as an approver.
PERSON_TOKENS = {name: env[f"{name.upper()}_TOKEN_SHA256"] for name in policy.people}
HMAC_KEY = env["LOG_HMAC_KEY"].encode()
ANCHOR_TOKEN = env["ANCHOR_TOKEN"]
if not HMAC_KEY or not ANCHOR_TOKEN or not all(AGENT_TOKENS.values()):
    raise ValueError("agent tokens, ANCHOR_TOKEN and LOG_HMAC_KEY must be set")
if not all(re.fullmatch(r"[0-9a-f]{64}", d) for d in PERSON_TOKENS.values()):
    raise ValueError("every person in the policy needs a token. Run: python manage.py init")
# A shared token would let one person act as two, or an agent act as a person.
known = [*PERSON_TOKENS.values(),
         *(hashlib.sha256(t.encode()).hexdigest() for t in AGENT_TOKENS.values())]
if len(set(known)) != len(known):
    raise ValueError("two people or agents share a token")


def keyed_hash(data):
    # Keyed, because a plain hash of a bank account number could be guessed.
    return hmac.new(HMAC_KEY, data, hashlib.sha256).hexdigest()


log = LogStore(env["LOG_DB"], policy.sha256, {a: policy.requester(a) for a in AGENT_TOKENS},
               [*AGENT_TOKENS.values(), ANCHOR_TOKEN, env["LOG_HMAC_KEY"], env["ERP_API_KEY"],
                env["ERP_API_SECRET"], env["MODEL_API_KEY"]], baseline.sha256, limits)
model = ModelRelay(env["MODEL_PROVIDER"], env["MODEL_NAME"], env["MODEL_API_KEY"],
                   env["MODEL_BASE_URL"])
erp = Erp(env["ERP_URL"], env["ERP_API_KEY"], env["ERP_API_SECRET"])
approvals = Approvals(log, erp, policy, baseline, keyed_hash, limits)
reviews = Reviews(log)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/v1/log/head")
def log_head(request: Request):
    """Read-only, for the anchor. Agents' tokens don't work here."""
    sent = request.headers.get("authorization", "").encode()
    if not hmac.compare_digest(sent, f"Bearer {ANCHOR_TOKEN}".encode()):
        return JSONResponse({"error": "not allowed"}, status_code=401)
    seq, entry_hash = log.head()
    return {"seq": seq, "entry_hash": entry_hash}


@app.post("/v1/actions")
async def actions(request: Request):
    return await answer(request, handle, MAX_BODY)


@app.post("/v1/approvals")
async def people(request: Request):
    return await answer(request, handle_person, MAX_BODY)


@app.post("/v1/review")
async def review(request: Request):
    return await answer(request, handle_reviewer, MAX_REVIEW_BODY)


@app.post("/v1/model")
async def model_call(request: Request):
    return await answer(request, handle_model, MAX_MODEL_BODY)


async def answer(request, handler, limit):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            break  # handled as malformed, without reading the rest
    status, response = await run_in_threadpool(
        handler, request.headers.get("authorization", ""), body
    )
    return JSONResponse(response, status_code=status)


def approval_needed(action):
    """What the log says about approval when the policy allows a request."""
    if action == PROPOSE:
        return "required before payment"
    return "not required: model call" if action == MODEL_CALL else "not required: read only"


def identify(header):
    token = header.removeprefix("Bearer ").encode() if header.startswith("Bearer ") else b""
    found = UNIDENTIFIED
    for agent, expected in AGENT_TOKENS.items():
        if hmac.compare_digest(token, expected.encode()):
            found = agent
    return found


def parse(body):
    """Return the request, or None if it isn't exactly the expected shape."""
    def no_repeats(pairs):
        if len({k for k, _ in pairs}) != len(pairs):
            raise ValueError("repeated key")
        return dict(pairs)

    if len(body) > MAX_BODY:
        return None
    try:
        data = json.loads(body, object_pairs_hook=no_repeats)
    except (ValueError, RecursionError):
        return None
    if (
        isinstance(data, dict)
        and set(data) == {"action", "params", "idempotency_key"}
        and isinstance(data["action"], str)
        and isinstance(data["params"], dict)
        and isinstance(data["idempotency_key"], str)
        and re.fullmatch(r"[A-Za-z0-9_-]{8,64}", data["idempotency_key"])
    ):
        return data
    return None


def safe_name(text):
    """Names chosen by the agent are logged only if they look like names."""
    return text if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", text) else "[invalid name]"


def handle(auth_header, body):
    request_id = str(uuid.uuid4())
    agent = identify(auth_header)
    request = parse(body)

    # Work out what can be logged. Values are logged only once validated.
    action, params = None, None
    shown = {"body_hmac": keyed_hash(body), "body_bytes": len(body)}
    if request:
        action = safe_name(request["action"])
        shown["fields"] = sorted(log.redact(safe_name(f)) for f in request["params"])
        if request["action"] in ACTIONS:
            try:
                params = ACTIONS[request["action"]][0].model_validate(request["params"])
                shown = params.model_dump()
            except ValidationError:
                pass

    entry = (request_id, agent)
    try:
        received = (*entry, "received", action, shown)
        content_hmac, earlier = None, None
        if request and agent != UNIDENTIFIED:
            # Only hashes of the key are kept, because the agent chooses its text.
            content = json.dumps([request["action"], request["params"]], sort_keys=True)
            content_hmac = keyed_hash(content.encode())
            earlier = log.receive(received, keyed_hash(request["idempotency_key"].encode()),
                                  content_hmac)
        else:
            log.write(*received)
        return decide(entry, action, params, shown, request, content_hmac, earlier)
    except sqlite3.Error:
        # Nothing an agent sends pays anything, so nothing is left half done.
        return 503, {"request_id": request_id, "decision": "refused",
                     "reason": "the log can't be written"}


def decide(entry, action, params, shown, request, content_hmac, earlier):
    request_id, agent = entry

    def deny(status, reason, save=False):
        response = {"request_id": request_id, "decision": "denied", "reason": reason}
        log.finish((*entry, "decision", action, shown), "denied", reason, None,
                   {"status": status, "body": response} if save else None)
        return status, response

    if agent == UNIDENTIFIED:
        return deny(401, "unknown agent")
    if request is None:
        return deny(400, "malformed request")

    if earlier:
        if not hmac.compare_digest(earlier["content_hmac"], content_hmac):
            return deny(409, "idempotency key already used with different content")
        if earlier["response"] is None:
            return deny(409, f"request {earlier['request_id']} has no known result yet")
        log.write(*entry, "decision", action, shown, decision="repeat",
                  reason=f"returned the saved response of request {earlier['request_id']}")
        return earlier["response"]["status"], earlier["response"]["body"]

    if not policy.allows(agent, request["action"]):
        known = "action" if request["action"] in ACTIONS else "unknown action"
        return deny(403, f"{known} not allowed by policy", save=True)
    if params is None:
        return deny(400, "invalid parameters", save=True)

    log.write(*entry, "decision", action, shown, decision="allowed",
              reason="allowed by policy", approval=approval_needed(action))

    if action == PROPOSE:
        return approvals.propose(entry, params, shown)

    result_entry = (*entry, "result", action, shown)
    response = {"request_id": request_id, "decision": "allowed", "reason": "allowed by policy"}
    try:
        if action == STATUS:
            result, summary = approvals.status_for(agent, params.approval_id)
        else:
            result, summary = ACTIONS[action][1](erp, params, request_id)
    except ErpRefused as e:
        response["error"] = str(e)
        log.finish(result_entry, "failed", str(e), None, {"status": 422, "body": response})
        return 422, response
    except ErpUnknown as e:
        # No response is saved, so a repeat is refused.
        response["error"] = f"{e}; the outcome is unknown"
        log.finish(result_entry, "unknown", str(e), None, None)
        return 502, response
    response["result"] = result
    log.finish(result_entry, "succeeded", summary, None, {"status": 200, "body": response})
    return 200, response


def handle_reviewer(auth_header, body):
    return handle_person(auth_header, body, ReviewRequest, reviews.handle, MAX_REVIEW_BODY)


def handle_person(auth_header, body, shape=PersonRequest, handler=approvals.handle,
                  limit=MAX_BODY):
    """A person's request. Agents' tokens are recognised, refused and logged."""
    request_id = str(uuid.uuid4())
    token = auth_header.removeprefix("Bearer ") if auth_header.startswith("Bearer ") else ""
    digest = hashlib.sha256(token.encode()).hexdigest()
    person = next((n for n, d in PERSON_TOKENS.items() if hmac.compare_digest(d, digest)), None)
    entry = (request_id, person or identify(auth_header))
    try:
        request = shape.model_validate_json(body) if len(body) <= limit else None
    except ValidationError:
        request = None
    action = request.label if request else None
    shown = (request.shown if request else
             {"body_hmac": keyed_hash(body), "body_bytes": len(body)})
    try:
        log.write(*entry, "received", action, shown)
        denial = ((403, "agents can't use the approval endpoint" if shape is PersonRequest else
                   "agents can't review") if entry[1] in AGENT_TOKENS
                  else (401, "unknown person") if not person
                  else (400, "malformed request") if not request else None)
        if denial:
            log.write(*entry, "decision", action, shown, decision="denied", reason=denial[1])
            return denial[0], {"request_id": request_id, "decision": "denied", "reason": denial[1]}
        return handler(entry, policy.roles(person), request)
    except sqlite3.Error:
        # If ERPNext had already been asked to pay, the log shows a start with no outcome.
        return 503, {"request_id": request_id, "decision": "refused",
                     "reason": "the log can't be written. If a payment had started, its outcome "
                               "is unknown: run unfinished"}


def handle_model(auth_header, body):
    """Relay a conversation to the AI model, with the same steps as an action.

    The log keeps a keyed hash of the conversation, not its text.
    """
    request_id = str(uuid.uuid4())
    agent = identify(auth_header)
    entry = (request_id, agent)
    shown = {"provider": model.provider or None, "model": model.name or None,
             "body_hmac": keyed_hash(body), "body_bytes": len(body)}
    names_a_model = False
    try:
        request = None
        if len(body) <= MAX_MODEL_BODY:
            data = json.loads(body)
            names_a_model = isinstance(data, dict) and "model" in data
            request = ModelRequest.model_validate(data)
    except (ValueError, RecursionError):  # includes pydantic's ValidationError
        request = None

    try:
        log.write(*entry, "received", MODEL_CALL, shown)

        def deny(status, reason):
            log.write(*entry, "decision", MODEL_CALL, shown, decision="denied", reason=reason)
            return status, {"request_id": request_id, "decision": "denied", "reason": reason}

        if agent == UNIDENTIFIED:
            return deny(401, "unknown agent")
        if not policy.allows(agent, MODEL_CALL):
            return deny(403, "action not allowed by policy")
        if names_a_model:
            return deny(400, "the agent can't choose the model")
        if request is None:
            return deny(400, "malformed request")
        if not model.configured:
            return deny(503, "no model is configured")

        stopped = log.allow_model_call((*entry, "decision", MODEL_CALL, shown),
                                       "allowed by policy", approval_needed(MODEL_CALL))
        if stopped:
            return deny(429, stopped)
        response = {"request_id": request_id, "decision": "allowed",
                    "reason": "allowed by policy"}
        try:
            response["result"], summary = model.ask(request)
        except ModelError as e:
            log.write(*entry, "result", MODEL_CALL, shown, decision="failed", reason=str(e))
            return 502, {**response, "error": str(e)}
        log.write(*entry, "result", MODEL_CALL, shown, decision="succeeded", reason=summary)
        return 200, response
    except sqlite3.Error:
        return 503, {"request_id": request_id, "decision": "refused",
                     "reason": "the log can't be written"}
