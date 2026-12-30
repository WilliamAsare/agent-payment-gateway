"""Keep an independent copy of the log's latest hash.

Asks the gateway for the latest sequence number and hash every minute and adds
them to a file only this container can write. It accepts no connections. With
--once it saves a single anchor and exits.
"""

import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

STORE = "/anchor/anchors.jsonl"


def save_anchor():
    request = urllib.request.Request(
        os.environ["GATEWAY_URL"] + "/v1/log/head",
        headers={"Authorization": f"Bearer {os.environ['ANCHOR_TOKEN']}"},
    )
    with urllib.request.urlopen(request, timeout=10) as answer:
        head = json.loads(answer.read(1000))
    seq, entry_hash = head["seq"], head["entry_hash"]
    if type(seq) is not int or seq < 0 or not re.fullmatch(r"[0-9a-f]{64}", entry_hash):
        raise ValueError("unexpected answer from the gateway")
    line = json.dumps({
        "anchored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seq": seq, "entry_hash": entry_hash,
    })
    with open(STORE, "a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())
    print(line)


if "--once" in sys.argv:
    save_anchor()
else:
    while True:
        try:
            save_anchor()
            wait = int(os.environ["INTERVAL_SECONDS"])
        except Exception as e:  # keep trying: the gateway may be restarting
            print(f"no anchor saved: {type(e).__name__}: {e}", file=sys.stderr)
            wait = 5  # a full interval here would double the unprotected time
        time.sleep(wait)
