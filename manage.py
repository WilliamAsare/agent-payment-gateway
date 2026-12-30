"""Project commands. Run `python manage.py <command>`.

init         create .env with random secrets, or add any that are missing
up           build and start everything, and wait until it is ready
ui           start the browser proxy on 127.0.0.1 (off by default)
ui-down      stop the browser proxy
seed         load the fake data and the gateway-svc user (safe to repeat)
permissions  save gateway-svc's effective ERPNext permissions as evidence
scan         search the repo for secrets (--staged: only what is being committed)
down         stop everything, keep the data
reset        stop everything and delete this project's data, including the log
"""

import json
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
GITLEAKS = (
    "zricethezav/gitleaks:v8.30.0"
    "@sha256:691af3c7c5a48b16f187ce3446d5f194838f91238f27270ed36eef6359a574d9"
)


def run(*args, capture=False, check=True):
    return subprocess.run(
        args,
        cwd=ROOT,
        check=check,
        text=True,
        encoding="utf-8",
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


def init():
    values = {
        "DB_ROOT_PASSWORD": secrets.token_hex(24),
        "ERP_ADMIN_PASSWORD": secrets.token_hex(12),
        "ERP_API_KEY": secrets.token_hex(12),
        "ERP_API_SECRET": secrets.token_hex(24),
        "AGENT_TOKEN": secrets.token_hex(24),
        "READONLY_AGENT_TOKEN": secrets.token_hex(24),
        "LOG_HMAC_KEY": secrets.token_hex(32),
        "ERP_UI_PORT": "8080",
    }
    ENV_FILE.touch(mode=0o600)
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
    compose("up", "-d", "--wait", "--wait-timeout", "900", "--build", "agent", "queue")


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
    report = json.loads(erp_script("report_permissions.py", capture=True).stdout)
    out = ROOT / "evidence" / "setup" / "gateway-svc-permissions.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"Wrote {out.relative_to(ROOT).as_posix()}")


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
    "permissions": permissions, "scan": scan, "down": down, "reset": reset,
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    try:
        COMMANDS[sys.argv[1]]()
    except subprocess.CalledProcessError as e:
        sys.exit(e.returncode)
