"""Process helpers, JSON state with atomic writes, and the event journal."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class Stop(Exception):
    """This night cannot go on; the running version stays as it is."""


@dataclass
class Result:
    code: int
    out: str
    seconds: float
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out

    def tail(self, n: int = 4000) -> str:
        return self.out[-n:]


def run(cmd, cwd=None, env=None, timeout=None, stdin=None, stop=None) -> Result:
    """Run to completion in its own process group; a timeout or a set `stop` event kills the whole group."""
    t0 = time.time()
    p = subprocess.Popen(cmd, cwd=cwd, env=env, shell=isinstance(cmd, str),
                         executable="/bin/bash" if isinstance(cmd, str) else None,
                         stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        while True:
            try:
                out, _ = p.communicate(stdin.encode() if stdin is not None else None, timeout=0.5 if stop else timeout)
                break
            except subprocess.TimeoutExpired:
                if not stop or stop.is_set() or timeout and time.time() - t0 > timeout:
                    raise
        late = False
    except subprocess.TimeoutExpired:
        late = True
        kill_group(p.pid)
        out, _ = p.communicate()
    except BaseException:
        kill_group(p.pid)
        raise
    return Result(p.returncode if not late else 124, out.decode("utf-8", "replace"), time.time() - t0, late)


def kill_group(pid: int) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.3)


def sweep(folder: Path) -> int:
    """Stop processes that were started with `folder` in their environment and outlived their command (Linux)."""
    mark, hit = str(folder).encode(), 0
    if len(mark) < 12 or not os.path.isdir("/proc"):
        return 0
    for sig in (signal.SIGTERM, signal.SIGKILL):
        left = []
        for p in os.listdir("/proc"):
            if p.isdigit() and int(p) != os.getpid():
                try:
                    if mark in Path(f"/proc/{p}/environ").read_bytes():
                        os.kill(int(p), sig)
                        left.append(p)
                except OSError:
                    pass
        hit = max(hit, len(left))
        if not left:
            break
        time.sleep(1)
    return hit


def write_json(path: Path, data) -> None:
    """Replace the file in one step, so that a crash leaves the old or the new content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


@contextmanager
def lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("another run is in progress")
        yield


class Journal:
    """Append-only event log; also printed, so that a person can follow along."""

    def __init__(self, path: Path):
        self.path, self.t0, self.events = path, time.time(), []
        path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, event: str, **data) -> None:
        rec = {"t": round(time.time() - self.t0, 1), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "event": event, **data}
        self.events.append(rec)
        with open(self.path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        text = " ".join(f"{k}={str(v)[:160]}" for k, v in data.items())
        print(f"[{rec['t']:7.1f}s] {event} {text}", flush=True)
