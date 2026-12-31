"""Checks that decide whether a release may run. No model has a say here.

A finding is only held against us if untouched upstream does not have it too, except for the
patches' own tests: those have no excuse.
"""
from __future__ import annotations

import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import data
from .config import Config
from .repo import Repo
from .util import Result, Stop, kill_group, run, sweep


# def x, class X, func x, export async function x, exports.x =, module.exports.x =
DEFINES = (r"(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:(?:def|class|func|fn|function)\s+|"
           r"(?:module\.)?exports\.(?=\w+\s*=))(\w+)")
SOURCES = [f"*.{x}" for x in ("py js mjs cjs jsx ts mts tsx vue svelte go rs rb java kt php cs toml yaml").split()]


@dataclass
class Problem:
    kind: str            # setup | names | test | duty | unused | start | data | upstream
    text: str            # evidence, for people and for the resolver
    patch: str = ""      # whose patch has to change; empty = not ours
    key: str = ""
    test: bytes = b""    # a test that a probe wrote, see probing.py
    after: float = 0     # it did its job first and stopped after this many seconds


@dataclass
class Tree:
    """One checkout with its dependencies installed."""
    path: Path
    commit: str
    setup: Result | None = None
    cache: dict = field(default_factory=dict)
    cut: threading.Event = field(default_factory=threading.Event)   # ends a long trial early: something else failed


class Checks:
    def __init__(self, cfg: Config, repo: Repo, log):
        self.cfg, self.repo, self.log = cfg, repo, log
        self.frozen, self.copy_lock = False, threading.Lock()
        self.wraps: bool | None = None

    def prepare(self, tree: Tree) -> Result:
        if tree.setup is None:
            tree.setup = self.command(self.cfg.setup, tree, timeout=900)
        return tree.setup

    def command(self, cmd: str, tree: Tree, timeout=None, stop=None, **extra) -> Result:
        with self.scratch() as tmp:
            return run(cmd, cwd=tree.path, env=self.cfg.env(NK_RELEASE=tree.path, NK_TMP=tmp, **extra), timeout=timeout, stop=stop)

    @contextmanager
    def scratch(self):
        """A private folder for one command; whatever it left running in the background is stopped."""
        base = self.cfg.state / "tmp"
        base.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="nk-", dir=base))
        try:
            yield tmp
        finally:
            sweep(tmp)
            shutil.rmtree(tmp, ignore_errors=True)

    # -- names, imports, arguments ------------------------------------------
    def lint(self, tree: Tree) -> dict[str, str]:
        """{finding without its line number: full line}"""
        if not self.cfg.lint:
            return {}
        if "lint" not in tree.cache:
            out = self.command(self.cfg.lint, tree, timeout=300).out
            tree.cache["lint"] = {re.sub(r":\d+(:\d+)?", "", ln, count=1): ln for ln in out.splitlines()
                                  if re.search(r":\d+", ln)}
        return tree.cache["lint"]

    # -- tests ----------------------------------------------------------------
    def tests(self, tree: Tree, files: list[str], duty: bool = False, stop=None) -> dict[str, str]:
        """{failed test id or file: output}. A failure must happen twice to count; one that used up all the time need not.
        A run that did not get to its list of failures has not passed. `stop` ends it early: every file counts as failed."""
        files = [f for f in files if duty or (tree.path / f).exists()]
        cmd = self.cfg.duty_test if duty else self.cfg.test
        if not files or not cmd:
            return {}

        def once(which):
            r = self.command(cmd, tree, timeout=self.cfg.test_timeout, NK_TESTS=" ".join(which), stop=stop)
            bad = re.findall(self.cfg.failed_line, r.out, re.M)
            if not r.ok and not bad:
                bad = [f for f in which if f in r.out] if len(which) > 1 else list(which)
                bad = bad or list(which)
            return dict.fromkeys(bad, r.out), r.timed_out

        first, late = once(files)
        if not first:
            return {}
        if late:
            return {k: "it did not finish in time\n" + excerpt(v, k) for k, v in first.items()}
        again = sorted({f for f in files for b in first if b.split("::")[0].endswith(f) or f.endswith(b.split("::")[0])})
        second, _ = once(again or files)
        return {k: excerpt(v, k) for k, v in second.items()}

    def is_test(self, path: str) -> bool:
        return bool(re.search(self.cfg.test_file, path))

    def test_names(self, text: str) -> set[str]:
        return {a or b for a, b in re.findall(self.cfg.test_name, text)}

    def added_tests(self, commit: str) -> set[str]:
        files = [f for f in self.repo.patch_files(commit) if self.is_test(f)]
        if not files:
            return set()
        diff = self.repo.git("diff", "-U0", f"{commit}^", commit, "--", *files)
        plus = "\n".join(x[1:] for x in diff.splitlines() if x.startswith("+") and not x.startswith("+++"))
        minus = "\n".join(x[1:] for x in diff.splitlines() if x.startswith("-") and not x.startswith("---"))
        return self.test_names(plus) - self.test_names(minus)

    # -- is the patched code still in use? ------------------------------------
    def symbols(self, commit: str) -> set[str]:
        files = [f for f in self.repo.patch_files(commit) if not self.is_test(f)]
        if not files:
            return set()
        diff = self.repo.git("diff", f"{commit}^", commit, "--", *files)
        names = set()
        for ln in diff.splitlines():
            m = re.match(r"^(?:@@.*@@\s*|\+\s*)" + DEFINES, ln)
            if m and len(m.group(1)) > 3:
                names.add(m.group(1))
        return names

    def uses(self, tree: Tree, names: set[str]) -> dict[str, int]:
        """How often each name is mentioned outside tests, docs and its own definition."""
        count = dict.fromkeys(names, 0)
        if not names:
            return count
        out = self.repo.git("grep", "-wInF", "-f", "-", "HEAD", "--", *SOURCES, cwd=tree.path, check=False, stdin="\n".join(names) + "\n")
        for ln in out.splitlines():
            parts = ln.split(":", 3)
            if len(parts) == 4 and not self.is_test(parts[1]):
                defined = set(re.findall(DEFINES, parts[3]))
                for w in set(re.findall(r"\w+", parts[3])) & names - defined:
                    count[w] += 1
        return count

    # -- the real service on a copy of the data --------------------------------
    def service(self, tree: Tree, folder: Path, port: int, stay: float = 0) -> Problem | None:
        """Start the release on `folder`, ask it to do its job, for `stay` seconds again and again, stop it."""
        cfg = self.cfg
        if listening(port):
            raise Stop(f"another program uses port {port}, so a rehearsal would talk to the wrong one; free it or set `port`")
        wrap = self.in_place(folder)
        env = cfg.env(NK_RELEASE=tree.path, NK_DATA=folder, NK_DATA_AS=cfg.data if wrap else folder, NK_PORT=port)
        logfile = folder.with_name(folder.name + ".log")
        with open(logfile, "wb") as out:
            p = subprocess.Popen([*wrap, "/bin/bash", "-c", cfg.rehearse_start], cwd=tree.path, env=env,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        end, r, t0 = time.time() + cfg.start_timeout, None, time.time()
        try:
            while time.time() < end:
                if p.poll() is not None:
                    text = logfile.read_text(errors="replace")[-6000:]
                    return Problem("start", f"The service exited with code {p.returncode} at start:\n{text}")
                r = run(cfg.rehearse_probe, cwd=tree.path, env=env, timeout=max(5, end - time.time()))
                if r.ok and p.poll() is None:
                    self.log("rehearsed", version=tree.commit[:12], seconds=round(time.time() - t0, 1))
                    return self.stays(p, tree, env, logfile, stay)
                time.sleep(1)
            text = logfile.read_text(errors="replace")[-5000:]
            return Problem("start", f"The service runs but does not do its job after {cfg.start_timeout} s.\n"
                                    f"Probe said:\n{r.tail(1500) if r else ''}\nService log:\n{text}")
        finally:
            try:
                p.terminate()
                p.wait(20)
            except subprocess.TimeoutExpired:
                pass
            kill_group(p.pid)
            p.wait()
            sweep(folder)

    def in_place(self, folder: Path) -> list[str]:
        """What to put before a command so that it finds the copy under the path of the real data. Empty if the system
        cannot do that; then stored paths may fail a trial, which the log says."""
        real = Path(self.cfg.data).resolve()
        wrap = [sys.executable, "-I", str(Path(__file__).with_name("inplace.py")), str(folder), str(real)]
        if self.wraps is None:
            inside = any(x.resolve().is_relative_to(real) for x in (self.cfg.state, self.cfg.app))
            tried = None if inside or not real.is_dir() else subprocess.run([*wrap, "true"], capture_output=True, text=True)
            self.wraps = tried is not None and tried.returncode == 0
            if not self.wraps:
                self.log("trial_path", in_place=False, why=tried.stderr[-300:] if tried else "the updater lives in the data folder")
        return wrap if self.wraps else []

    def stays(self, p, tree: Tree, env: dict, logfile: Path, stay: float) -> Problem | None:
        """Some faults need time: a timer, a leak, a connection that expires. Ask at growing distances, and at the end."""
        t0, gap = time.time(), 15.0
        while (left := t0 + stay - time.time()) > 0:
            until = time.time() + min(gap, left)
            while time.time() < until and p.poll() is None and not tree.cut.is_set():
                time.sleep(min(0.5, max(0.01, until - time.time())))
            if tree.cut.is_set():
                return None
            gap, said = min(gap * 2, 120), ""
            for _ in range(2):          # a miss must happen twice to count
                if p.poll() is not None:
                    said = f"it exited with code {p.returncode}"
                    break
                r = run(self.cfg.rehearse_probe, cwd=tree.path, env=env, timeout=self.cfg.start_timeout)
                if r.ok:
                    said = ""
                    break
                said = f"the probe said:\n{r.tail(1500)}"
            if said:
                after = round(time.time() - t0, 1)
                return Problem("start", f"The service worked at first and stopped doing its job within {after} s: {said}\n"
                               f"Service log:\n{logfile.read_text(errors='replace')[-5000:]}", key="later", after=after)
        if stay:
            self.log("kept_working", version=tree.commit[:12], seconds=round(time.time() - t0))
        return None

    def copy_data(self, name: str) -> Path:
        """A fresh copy for one rehearsal. All rehearsals of a night start from the same frozen, made-safe copy."""
        base = self.cfg.state / "rehearsal"
        with self.copy_lock:
            before = base / "before"
            if not self.frozen:
                if gone := data.copy(self.cfg.data, before, self.cfg.copy_exclude, self.cfg.copy_link, follow=True):
                    self.log("not_in_the_trial", links=gone)
                if self.cfg.sanitize:
                    r = run(self.cfg.sanitize, env=self.cfg.env(NK_DATA=before, NK_PORT=self.cfg.port), timeout=120)
                    if not r.ok:
                        raise RuntimeError(f"could not make the data copy safe: {r.tail(500)}")
                self.frozen = True
        if name == "before":
            return before
        folder = base / name
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(before, folder, symlinks=True, copy_function=lambda a, b: (
            data.link_or_copy if data.skipped(Path(a).relative_to(before), self.cfg.copy_link) else shutil.copy2)(a, b))
        if self.cfg.sanitize:       # the port differs when several rehearsals overlap
            run(self.cfg.sanitize, env=self.cfg.env(NK_DATA=folder, NK_PORT=self.port(name)), timeout=120)
        return folder

    def port(self, name: str) -> int:
        """Each rehearsal slot has its own block of ports."""
        slots = ("before", "after", "control", "pure")
        return self.cfg.port + 10 * (slots.index(name) if name in slots else len(slots))


def listening(port: int) -> bool:
    for host in ("127.0.0.1", "::1"):
        try:
            socket.create_connection((host, port), timeout=1).close()
            return True
        except OSError:
            pass
    return False


def excerpt(text: str, key: str, limit: int = 5000) -> str:
    """The part of a test log that talks about `key`."""
    name = key.split("::")[-1].split("[")[0]
    at = [m.start() for m in re.finditer(re.escape(name), text)]
    if not at or len(text) <= limit:
        return text[-limit:]
    start = max(0, at[0] - 300)
    return text[start:start + limit]
