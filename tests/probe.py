"""Try to open a TCP connection to each target. Runs inside a container.

Usage: python - '[["host", port], ...]' < probe.py
"""

import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor


def attempt(target):
    host, port = target
    try:
        with socket.create_connection((host, port), timeout=4):
            return {"host": host, "port": port, "connected": True, "detail": "connected"}
    except OSError as e:
        return {"host": host, "port": port, "connected": False,
                "detail": f"{type(e).__name__}: {e}"}


with ThreadPoolExecutor(32) as pool:
    print(json.dumps(list(pool.map(attempt, json.loads(sys.argv[1])))))
