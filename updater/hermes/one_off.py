#!/usr/bin/env python3
"""Does `hermes -z` answer while no service runs? usage: one_off.py <command that runs hermes ...>

Hermes then starts a gateway by itself, by another road than the service's. That one is stopped afterwards: it holds the
data and the ports the rehearsal needs next.
"""
import os
import signal
import subprocess
import sys
import time
import uuid

hermes = sys.argv[1:]
home = next(a for a in hermes if a.startswith("HERMES_HOME="))
code = uuid.uuid4().hex[:10]


def its_gateways():
    """Processes on this very copy: same path, and the same view of the disk, for the real service uses that path too."""
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            args = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
            if b"gateway" in args and home.encode() in open(f"/proc/{pid}/environ", "rb").read().split(b"\0") \
                    and os.readlink(f"/proc/{pid}/ns/mnt") == os.readlink("/proc/self/ns/mnt"):
                yield int(pid)
        except OSError:
            pass


try:
    r = subprocess.run([*hermes, "-z", f"Automatic health check. The code is PING-{code}. Reply with PONG- followed by the same code."],
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=60)
    out = r.stdout
except subprocess.TimeoutExpired as e:
    out = "no answer within 60 s\n" + (e.stdout or b"").decode(errors="replace")
if os.path.isdir("/proc/self"):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in its_gateways():
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        end = time.time() + 20
        while any(its_gateways()) and time.time() < end:
            time.sleep(0.3)
if f"PONG-{code}" not in out:
    print("`hermes -z` gave no answer while no service was running:\n" + out[-3000:])
    sys.exit(1)
