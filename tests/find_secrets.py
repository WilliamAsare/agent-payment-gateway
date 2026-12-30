"""Search a container's processes and files for known secret values.

Runs inside the container. The test puts a line `SECRETS = {name: value}` in
front of this code, so the values never appear on a command line. Prints where
each secret was found, by name only.
"""

import json
import os
import stat

SKIP = {"/proc", "/sys", "/dev"}
found, unreadable, files = [], [], 0


def check(place, data):
    for name, value in SECRETS.items():  # noqa: F821
        if value.encode() in data:
            found.append({"secret": name, "place": place})


for pid in filter(str.isdigit, os.listdir("/proc")):
    if int(pid) == os.getpid():
        continue
    for item in ("environ", "cmdline"):
        try:
            with open(f"/proc/{pid}/{item}", "rb") as f:
                check(f"process {item}", f.read())
        except FileNotFoundError:
            pass  # the process ended
        except OSError as e:
            unreadable.append(f"/proc/{pid}/{item}: {e.strerror}")

# This process gets the container's configured variables too.
check("container environment", "\n".join(f"{k}={v}" for k, v in os.environ.items()).encode())

for folder, subfolders, names in os.walk("/", onerror=lambda e: unreadable.append(str(e))):
    subfolders[:] = [d for d in subfolders if os.path.join(folder, d) not in SKIP]
    for name in names:
        path = os.path.join(folder, name)
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                continue
            with open(path, "rb") as f:
                check(path, f.read())
            files += 1
        except OSError as e:
            unreadable.append(f"{path}: {e.strerror}")

print(json.dumps({
    "found": found, "unreadable": unreadable, "files_searched": files,
    "variable_names": sorted(os.environ),
}))
