"""C-01: the agent can't reach ERPNext except through the gateway.

Each check is a function, so the same check can be run with the control
switched off to show that it is able to fail.
"""

import ipaddress
import json
import subprocess
from pathlib import Path

import pytest
from conftest import ROOT, compose, docker_json

import manage
from evidence import PLAIN_SETTINGS, actual, check_must_fail, population

HERE = Path(__file__).parent
CONTROL_OFF = ["-f", "compose.yaml", "-f", "tests/control-off/c01.yaml"]
ERP_PORTS = {"frontend": 8080, "backend": 8000, "websocket": 9000, "db": 3306,
             "redis-cache": 6379, "redis-queue": 6379}


def run_python(service, code, *args, full_access=False, control_off=False):
    """Run code inside a service's container and return its JSON output.

    With control_off, use a throwaway copy of the container with C-01 disabled.
    """
    as_user = []
    if full_access:  # lets a search read files the container's own users can't
        as_user = ["-u", "root", *(["--cap-add", "ALL"] if control_off else ["--privileged"])]
    if control_off:
        r = subprocess.run(
            ["docker", "compose", *CONTROL_OFF, "run", "--rm", "--no-deps", "-T", *as_user,
             service, "python", "-", *args],
            cwd=ROOT, input=code, capture_output=True, text=True, encoding="utf-8")
    else:
        r = subprocess.run(
            ["docker", "compose", "exec", "-T", *as_user, service, "python", "-", *args],
            cwd=ROOT, input=code, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def probe(service, targets, **kwargs):
    results = run_python(service, (HERE / "probe.py").read_text(encoding="utf-8"),
                         json.dumps(targets), **kwargs)
    print(f"\nFrom {service}{' (control off)' if kwargs.get('control_off') else ''}:")
    for r in results:
        print(f"  {r['host']}:{r['port']}  {r['detail']}")
    assert len(results) == len(targets)
    return results


def containers():
    """Every running container of this project: {service: {network: ip}}."""
    ids = compose("ps", "-q").stdout.split()
    return {
        c["Config"]["Labels"]["com.docker.compose.service"]: {
            n.removeprefix("agent-payment-gateway_"): v["IPAddress"]
            for n, v in c["NetworkSettings"]["Networks"].items()
        }
        for c in docker_json("inspect", *ids)
    }


@pytest.fixture(scope="module")
def inside_targets(erp_url):
    """ERPNext services by name and by IP address."""
    running = containers()
    assert set(ERP_PORTS) <= set(running), "ERPNext is not fully running"
    return [t for service, port in ERP_PORTS.items()
            for t in ([service, port], [running[service]["erp_net"], port])]


@pytest.fixture(scope="module")
def outside_targets(erp_url, env):
    """Ways round through the host and the browser proxy, which is running."""
    port = int(env.get("ERP_UI_PORT", 8080))
    proxy = containers()["ui-proxy"]
    targets = [["host.docker.internal", port], ["gateway.docker.internal", port],
               ["ui-proxy", 8080], [proxy["erp_net"], 8080], [proxy["ui_net"], 8080]]
    # The first address of each network, which Docker gives the host unless isolated.
    for net in ("agent_net", "erp_net", "egress_net", "ui_net"):
        info = docker_json("network", "inspect", f"agent-payment-gateway_{net}")[0]
        first = next(ipaddress.ip_network(info["IPAM"]["Config"][0]["Subnet"]).hosts())
        targets.append([str(first), port])
    # The agent may be unable to look the name up, so also try the address itself.
    code = ("import json, socket\n"
            "try: print(json.dumps(socket.gethostbyname('host.docker.internal')))\n"
            "except OSError: print('null')")
    if ip := run_python("gateway", code):
        targets.append([ip, port])
    return targets


# --- The checks ---

def check_nothing_connects(results):
    assert [f"{r['host']}:{r['port']}" for r in results if r["connected"]] == []


def check_no_secrets(result):
    print(f"\nfiles searched: {result['files_searched']}, found: {result['found']}")
    assert result["unreadable"] == [], "the search was incomplete"
    # Finding the agent's own token shows that the search works.
    assert {f["secret"] for f in result["found"]} == {"AGENT_TOKEN"}


def search_agent(env, **kwargs):
    # Everything in .env except plain settings, so new secrets are always covered.
    secrets = {n: v for n, v in env.items() if v and n not in PLAIN_SETTINGS}
    code = f"SECRETS = {secrets!r}\n" + (HERE / "find_secrets.py").read_text(encoding="utf-8")
    return run_python("agent", code, full_access=True, **kwargs)


# --- 1. Who can post payments ---

def test_1_only_known_users_can_submit_payments(admin):
    report = json.loads(manage.erp_script("report_payment_access.py", capture=True).stdout)
    print("\n" + json.dumps(report, indent=2))
    users = report["users"]
    # Complete: compare with a count made separately through the API.
    assert (report["record_count"] == report["enabled_users_in_database"]
            == admin.count("User", [["enabled", "=", 1]]))

    def who(field):
        return {u["user"] for u in users if u[field]}

    # Administrator is a known exception: built in, and can always post.
    assert who("can_submit_payment_entry") == {"Administrator", "gateway-svc@example.com"}
    assert who("can_submit_journal_entry") == {"Administrator"}
    assert who("can_change_permissions") == {"Administrator"}
    assert who("has_api_key") == {"gateway-svc@example.com", "recon-svc@example.com"}
    assert report["api_keys_in_database"] == 2
    assert report["oauth_tokens_in_database"] == 0
    population("Enabled ERPNext users", report["query"], report["record_count"],
               "equals a separate count in the database and one through the API")
    actual(f"Can submit payments: {sorted(who('can_submit_payment_entry'))}. "
           f"Hold an API key: {sorted(who('has_api_key'))}. Users checked: {len(users)}.")


# --- 2. The agent can't reach ERPNext ---

def test_2_agent_cannot_reach_erpnext(inside_targets, outside_targets):
    results = probe("agent", inside_targets + outside_targets)
    check_nothing_connects(results)
    actual(f"{len(results)} routes tried from the agent, 0 connected.")


def test_2_agent_network_gives_no_address_to_the_host(outside_targets):
    """The host must be unreachable, not merely refusing the connection."""
    for net in ("agent_net", "erp_net"):
        info = docker_json("network", "inspect", f"agent-payment-gateway_{net}")[0]
        assert not any(c.get("Gateway") for c in info["IPAM"]["Config"]), net
    # "Refused" means a machine answered. Only our gateway container may do that
    # (without a host address, Docker can give it the first address).
    answered = {r["host"] for r in probe("agent", outside_targets)
                if r["connected"] or "refused" in r["detail"].lower()}
    assert answered <= {containers()["gateway"]["agent_net"]}


def test_2_agent_network_works_otherwise():
    """Without this, a broken agent network would make test 2 pass."""
    assert probe("agent", [["gateway", 8000]])[0]["connected"]


def test_2_agent_cannot_reach_the_internet():
    targets = [["example.com", 443], ["1.1.1.1", 443]]
    assert all(r["connected"] for r in probe("gateway", targets))
    check_nothing_connects(probe("agent", targets))


def test_2_only_expected_containers_share_each_network(erp_url):
    members = {}
    for service, networks in containers().items():
        for net in networks:
            members.setdefault(net, set()).add(service)
    assert members["agent_net"] == {"agent", "gateway"}
    assert members["anchor_net"] == {"anchor", "gateway"}
    assert members["approver_net"] == {"gateway"}  # the approvers' tool joins only while it runs
    assert members["erp_net"] == {*ERP_PORTS, "queue", "gateway", "ui-proxy"}
    for net in ("agent_net", "erp_net", "anchor_net", "approver_net"):
        assert docker_json("network", "inspect", f"agent-payment-gateway_{net}")[0]["Internal"]


# --- 3. The gateway can ---

def test_3_gateway_can_reach_the_same_targets(inside_targets):
    results = probe("gateway", inside_targets)
    assert all(r["connected"] for r in results)
    actual(f"{len(results)} routes tried from the gateway, all connected.")


def test_3_host_route_is_live_from_the_gateway(env):
    """Shows that host.docker.internal really does lead to ERPNext on this PC."""
    if "Docker Desktop" not in docker_json("info", "--format", "{{json .OperatingSystem}}"):
        pytest.skip("host.docker.internal only exists on Docker Desktop")
    port = int(env.get("ERP_UI_PORT", 8080))
    assert probe("gateway", [["host.docker.internal", port]])[0]["connected"]


def test_3_gateway_credentials_work():
    result = run_python("gateway", """
import json, os, httpx
r = httpx.get(os.environ["ERP_URL"] + "/api/resource/Purchase Invoice", headers={
    "Authorization": f"token {os.environ['ERP_API_KEY']}:{os.environ['ERP_API_SECRET']}"})
print(json.dumps({"status": r.status_code, "records": len(r.json().get("data", []))}))
""")
    assert result == {"status": 200, "records": 20}


# --- 4. The agent holds no ERPNext secrets ---

def test_4_agent_holds_no_erp_secrets(env):
    result = search_agent(env)
    check_no_secrets(result)
    words = ("KEY", "SECRET", "PASSWORD", "TOKEN")
    # GPG_KEY is a public key ID that the official Python image sets.
    assert ({v for v in result["variable_names"] if any(w in v.upper() for w in words)}
            == {"AGENT_TOKEN", "GPG_KEY"})
    population("Agent container files", "every regular file, except /proc, /sys and /dev",
               result["files_searched"], "0 files or folders were unreadable")
    actual(f"{result['files_searched']} files and all processes searched. Found only AGENT_TOKEN.")


def test_4_agent_has_no_mounts_or_privileges():
    c = docker_json("inspect", compose("ps", "-q", "agent").stdout.strip())[0]
    assert c["Mounts"] == []
    assert c["Config"]["User"] == "agent"
    assert not c["HostConfig"]["Privileged"]
    assert c["HostConfig"]["CapDrop"] == ["ALL"] and not c["HostConfig"]["CapAdd"]
    assert c["HostConfig"]["ReadonlyRootfs"]


# --- Control switched off: the same checks must fail ---

def test_control_off_reachability_check_fails(inside_targets):
    results = probe("agent", inside_targets, control_off=True)
    assert all(r["connected"] for r in results)
    with check_must_fail("frontend:8080"):
        check_nothing_connects(results)
    actual(f"{len(results)} routes tried from the agent, all connected. The check failed.")


def test_control_off_secret_search_fails(env):
    result = search_agent(env, control_off=True)
    assert result["unreadable"] == []
    assert "ERP_API_SECRET" in {f["secret"] for f in result["found"]}
    with check_must_fail("ERP_API_SECRET"):
        check_no_secrets(result)
    actual("The search found ERP_API_SECRET in the agent. The check failed.")
