# Agent payment gateway

A control gateway that sits between an AI agent and an ERP system. It decides
what the agent may do, records every request, and is the only route to the ERP.
This is a portfolio project about audit evidence. All data is fake, and it isn't
production software.

**Status:** milestone 3 of 6. The gateway accepts four actions, applies a
default-deny policy and writes every request to a log. The log isn't
tamper-evident yet, and the agent logic isn't built. See
[PHASE-1-BRIEF.md](PHASE-1-BRIEF.md) for the full plan.

## Setup

You need Docker (about 8 GB of disk and 3 GB of free memory) and Python 3.12 or newer.

```
git config core.hooksPath .githooks
python manage.py init     # writes random passwords and keys to .env, keeps existing ones
python manage.py up       # first run takes several minutes
python manage.py seed     # safe to repeat
python manage.py ui       # http://127.0.0.1:8080
```

Log in as `Administrator` with `ERP_ADMIN_PASSWORD` from `.env`, then open
**Purchase Invoice** to see the 30 unpaid invoices. `python manage.py ui-down`
closes the browser access again.

## Tests

```
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt      # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest -v                      # Windows: .venv\Scripts\python
```

## How the network is set up

| Network | Members | Route out |
|---|---|---|
| `agent_net` | agent, gateway | None |
| `erp_net` | ERPNext services, gateway, browser proxy when on | None |
| `egress_net` | gateway | Internet |
| `ui_net` | browser proxy when on | Internet |

Docker containers can only reach others on a network they share. The gateway is
the only running service on both `agent_net` and `erp_net`, so it is the agent's
only path to ERPNext. Two settings make the first two networks stricter:

- **internal** removes the route to the internet.
- **isolated** removes the address Docker normally gives the host computer on
  the network. Without it, the agent could connect to ports published on the
  host.

ERPNext publishes no port. The browser proxy is a separate service, off by
default, that publishes one on `127.0.0.1`.

## C-01 tests

`tests/test_c01_no_direct_access.py` checks who can post payments in ERPNext,
that the agent can't reach ERPNext by name, IP address or through the host, that
the gateway can, and that the agent holds no ERPNext secrets. Two extra runs use
a throwaway agent container with the control switched off
(`tests/control-off/c01.yaml`) to show the checks can fail.

Known exception: ERPNext's built-in `Administrator` can always post payments.

## How a request is handled

The agent sends `POST /v1/actions` with `action`, `params` and
`idempotency_key`. The gateway then:

1. Identifies the agent from its token.
2. Writes a `received` log entry. If that fails, the request is refused.
3. Checks the policy and the inputs, and calls the approval hook, which approves
   everything in phase 1.
4. Writes a `decision` entry.
5. If allowed, calls ERPNext and writes a `result` entry.

[policy/policy.yaml](policy/policy.yaml) lists what each agent may do. Anything
else is denied, and the gateway won't start if the file is missing or invalid.
Changes take effect when the gateway restarts.

- **Payments:** the agent names an invoice and nothing else. The gateway reads
  the supplier and amount from ERPNext and pays the full balance. The gateway's
  request ID becomes the payment's reference number in ERPNext.
- **Repeated requests:** the same key and content returns the first response
  without paying again. If the first outcome is unknown, for example because the
  connection dropped, the repeat is refused until someone checks ERPNext.
- **What the log leaves out:** tokens, keys and full account numbers. For a
  rejected request it records the field names and a keyed hash of the content,
  not the values.

## C-02 tests

`tests/test_c02_permission_proxy.py` compares the live policy with the one
committed to git, sends every allowed action, and sends 20 kinds of request that
must be denied, checking that each is logged and ERPNext is unchanged. A
throwaway gateway with the policy check replaced
(`tests/control-off/policy_off.py`) shows the checks can fail. The gateway
itself has no setting that turns the policy off.

## The gateway's ERPNext user

`gateway-svc` has one custom role and no password, only an API key. Its
effective permissions, including any it inherits from built-in roles, are saved
in [evidence/setup/gateway-svc-permissions.json](evidence/setup/gateway-svc-permissions.json).
Refresh them with `python manage.py permissions`.
