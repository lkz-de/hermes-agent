"""One night, from fetching upstream to a healthy running version."""
from __future__ import annotations

import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from pathlib import Path

from . import data, probing, resolver
from .config import Config
from .repo import TRAILER, Repo
from .util import Journal, Stop, lock, read_json, run, sweep, write_json
from .verify import Checks, Problem, Tree


class GiveUp(Exception):
    """This upstream version cannot be made to work tonight."""

    def __init__(self, reason: str, problems: list[Problem] = ()):
        super().__init__(reason)
        self.problems = list(problems)


def crash_point(name: str) -> None:
    """Tests kill the updater here with NK_TEST_CRASH=<name>."""
    if os.environ.get("NK_TEST_CRASH") == name:
        os.kill(os.getpid(), 9)


class Engine:
    def __init__(self, cfg: Config, night: str | None = None):
        self.cfg = cfg
        self.night = night or time.strftime("%Y-%m-%d")
        self.log = Journal(cfg.state / "nights" / f"{self.night}.jsonl")
        self.repo = Repo(cfg.state / "repo.git")
        self.checks = Checks(cfg, self.repo, self.log)
        self.state = read_json(cfg.state / "state.json", {})
        self.deadline = time.time() + cfg.night_seconds
        self.spend = 0.0
        self.patches: dict[str, str] = {}
        self.notes: list[str] = []
        self.told: set[tuple[str, str]] = set()
        self.refused = ""                               # the model did not even start: a limit, an outage, a login
        self.doubtful: set[str] = set()                 # patches that broke a promise tonight: look there first
        self.pure: Tree | None = None
        self.alone: dict[tuple, Problem | None] = {}      # upstream commit and stay -> what is wrong with it by itself
        self.fair: bool | None = None                   # does plain upstream do the job at today's base?
        self.control_lock, self.measured = threading.Lock(), -1.0
        self.probed: set[str] = set()                   # patches a model has been asked about tonight
        self.near: set[str] | None = None               # patches it should look at; None = we did not get that far
        self.looked: set[str] = set()                   # those it has really looked at
        self.probe_spend, self.probe_off = 0.0, not (cfg.probe_usd and cfg.resolver and cfg.duty_test)
        self.good: dict = {}                            # the finished version before a probe found something
        self.tell: list[str] = []
        self.stay = 0.0                                 # how long plain upstream has to keep working to be cleared

    # -- set-up ------------------------------------------------------------
    def save(self) -> None:
        write_json(self.cfg.state / "state.json", self.state)

    def adopt(self, checkout: Path, base: str | None = None, patches: list[str] | None = None) -> None:
        """Take over an existing install: every commit above upstream becomes one named patch."""
        cfg = self.cfg
        self.repo.create()
        exclude = self.repo.path / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text(".nk/\n__pycache__/\n*.pyc\n.pytest_cache/\n.venv/\nnode_modules/\n")
        self.repo.fetch(cfg.upstream_url, cfg.upstream_branch)
        self.repo.git("fetch", "-q", "--no-tags", str(checkout), "+HEAD:refs/nightkeep/adopted")
        tip = self.repo.sha("refs/nightkeep/adopted")
        base = self.repo.sha(base) if base else self.repo.git("merge-base", tip, "refs/nightkeep/upstream")
        rel = cfg.state / "releases" / f"{self.night}-start"
        self.repo.worktree(rel, base)
        names, seen = {}, set()
        for i, (name, commit) in enumerate(self.repo.stack(base, tip)):
            if patches and i < len(patches):
                name = patches[i]
            while name in seen:
                name += "-2"
            seen.add(name)
            if self.repo.pick(rel, commit) is not None:
                raise Stop(f"patch {name} does not apply to its own base")
            self.repo.label(rel, name)
            names[name] = self.repo.sha("HEAD", rel)
            self.repo.git("update-ref", f"refs/nightkeep/original/{name}", names[name])
        if not names:
            raise Stop("no own commits found above upstream")
        tree = Tree(rel, self.repo.sha("HEAD", rel))
        if not self.checks.prepare(tree).ok:
            raise Stop("dependencies do not install: " + tree.setup.tail())
        self.refresh_duty(rel)
        self.repo.git("update-ref", "refs/nightkeep/release/current", tree.commit)
        self.state = {"current": {"release": str(rel), "commit": tree.commit, "base": base, "night": self.night},
                      "original": names, "held": 0}
        if cfg.data and cfg.rehearse_start:
            self.normal_changes()       # stops here if the version you run today cannot pass its own rehearsal
        self.save()
        point(cfg.app, rel)
        self.log("adopted", base=base[:12], patches=len(names))

    def refresh_duty(self, release: Path) -> None:
        """Take in duty tests written since. Ones a repair has adapted to a newer upstream stay as they are."""
        src, dst = self.cfg.duty_dir, release / ".nk" / "duty"
        if not src or not src.is_dir():
            return
        fresh = release.name.endswith("-start")         # nothing has been adapted yet
        dst.mkdir(parents=True, exist_ok=True)
        for p in src.iterdir():
            if p.is_dir() and (fresh or not (dst / p.name).exists()):
                shutil.copytree(p, dst / p.name, dirs_exist_ok=True)
            elif p.is_dir():                            # tests written since, for a change that had some already
                for f in p.rglob("*"):
                    if f.is_file() and not (dst / p.name / f.relative_to(p)).exists():
                        (dst / p.name / f.relative_to(p)).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(f, dst / p.name / f.relative_to(p))
            elif p.is_file():
                shutil.copy2(p, dst / p.name)

    def check(self) -> list[tuple[bool, str]]:
        """Is the setup worth trusting? [(ok, what was found)]"""
        cfg, cur, c, out = self.cfg, self.state["current"], self.checks, []
        tree = Tree(Path(cur["release"]), cur["commit"])
        c.prepare(tree)
        self.refresh_duty(tree.path)
        out.append((not cfg.probe or self.healthy(30), "the live service passes the probe"))
        if cfg.data and cfg.rehearse_start:
            bad = self.rehearse_once(tree, "after")
            out.append((not bad, "today's version passes the rehearsal" + (f": {bad.text[-1500:]}" if bad else "")))
        else:
            out.append((False, "no rehearsal is set up: bad versions show only after the switch"))
        for name, commit in self.repo.stack(cur["base"], cur["commit"]):
            tests = [f for f in self.repo.patch_files(commit) if c.is_test(f)]
            duty = [f".nk/duty/{name}"] if (cfg.duty_dir and (cfg.duty_dir / name).is_dir()) else []
            if not tests and not duty:
                out.append((False, f"{name}: no test at all, so nobody will notice when it stops working"))
                continue
            red = {**c.tests(tree, tests), **c.tests(tree, duty, True)}
            out.append((not red, f"{name}: its tests pass" + (f", except {', '.join(red)}\n{next(iter(red.values()))[-1500:]}" if red else "")))
            idle = bool(self.pass_without(tree, cur["base"], [name], {name: self.repo.patch_files(commit)}))
            out.append((not idle, f"{name}: its tests " + ("also pass without it, so they prove nothing" if idle else "fail without it, as they should")))
        return out

    def promises(self, only: list[str] = (), usd: float = 2.0) -> list[tuple[bool, str]]:
        """Have the missing tests written, one per promise in a patch's description. Only tests that pass on today's
        version, three times in a row, are kept. They go into the owner's duty folder, to be read and corrected."""
        cfg, cur, out = self.cfg, self.state["current"], []
        if not cfg.duty_dir or not cfg.duty_test or not cfg.resolver:
            raise Stop("this needs duty_dir, duty_test and a resolver in the settings")
        stack = dict(self.repo.stack(cur["base"], cur["commit"]))
        if set(only) - set(stack):
            raise Stop("no such change: " + ", ".join(sorted(set(only) - set(stack))))
        tree = Tree(cfg.state / "promises", cur["commit"])
        self.repo.worktree(tree.path, tree.commit)
        try:
            if not self.checks.prepare(tree).ok:
                raise Stop("dependencies do not install: " + tree.setup.tail())
            for name in only or stack:
                out.append(self.write_promises(tree, name, stack[name], usd))
        finally:
            self.repo.remove(tree.path)
        return out

    def write_promises(self, tree: Tree, name: str, commit: str, usd: float) -> tuple[bool, str]:
        cfg, folder, said, new = self.cfg, f".nk/duty/{name}", "", {}
        for go in range(2):
            self.repo.git("checkout", "-q", "--force", tree.commit, cwd=tree.path)
            self.repo.git("clean", "-qfd", cwd=tree.path)
            shutil.rmtree(tree.path / ".nk", ignore_errors=True)
            if cfg.duty_dir.is_dir():
                shutil.copytree(cfg.duty_dir, tree.path / ".nk" / "duty")
            here = tree.path / folder
            here.mkdir(parents=True, exist_ok=True)
            have = sorted(str(p.relative_to(here)) for p in here.rglob("*") if p.is_file())
            for rel, text in new.items():       # its own first try, to be corrected
                (here / rel).write_bytes(text)
            self.give_tools(tree.path)
            r, cost, summary = resolver.call(cfg, tree.path, resolver.promises_task(
                self.repo, name, commit, folder, have, said), cfg.resolver_timeout, usd)
            self.spend += cost
            self.log("promises", patch=name, ok=r.ok, usd=round(cost, 4), summary=summary[:600])
            new = {str(p.relative_to(here)): p.read_bytes() for p in here.rglob("*")
                   if p.is_file() and str(p.relative_to(here)) not in have and "promises" in p.name and p.suffix != ".pyc"}
            if not new:
                return r.ok, f"{name}: no new tests. {summary}"
            # judge them in a clean checkout, next to the tests that were there before
            self.repo.git("checkout", "-q", "--force", tree.commit, cwd=tree.path)
            self.repo.git("clean", "-qfd", cwd=tree.path)
            shutil.rmtree(tree.path / ".nk", ignore_errors=True)
            if cfg.duty_dir.is_dir():
                shutil.copytree(cfg.duty_dir, tree.path / ".nk" / "duty")
            for rel, text in new.items():
                (here / rel).parent.mkdir(parents=True, exist_ok=True)
                (here / rel).write_bytes(text)
            files = [f"{folder}/{rel}" for rel in new]
            for _ in range(3):
                t = self.checks.command(cfg.duty_test, tree, timeout=cfg.test_timeout, NK_TESTS=" ".join(files))
                if not t.ok:
                    said = t.out
                    break
            else:
                for rel, text in new.items():
                    (cfg.duty_dir / name / rel).parent.mkdir(parents=True, exist_ok=True)
                    (cfg.duty_dir / name / rel).write_bytes(text)
                return True, f"{name}: added {', '.join(new)}. {summary}"
        return False, f"{name}: the tests it wrote do not pass on today's version, so none was kept\n{said[-1500:]}"

    # -- the night -----------------------------------------------------------
    def run_night(self) -> dict:
        with lock(self.cfg.state / "lock"):
            t0 = time.time()
            self.recover()
            if self.cfg.probe and not self.healthy(10):
                self.log("found_down")
                self.make_sure_it_runs("", "")      # first the service, then the update
            outcome, reason, asked, waiting = "held", "", [], False
            try:
                outcome, reason = self.advance()
            except (GiveUp, Stop) as e:
                reason = str(e)
                waiting = bool(getattr(e, "problems", ())) and all(p.kind == "upstream" for p in e.problems)
            except Exception as e:  # a bug of ours must never take the service down
                reason = f"internal error: {type(e).__name__}: {e}"
                self.log("internal_error", error=reason)
            outcome, reason = self.make_sure_it_runs(outcome, reason)
            again = self.state.get("counted") == self.night     # a second try the same night is not another night
            self.state["counted"] = self.night
            self.state["held"] = 0 if outcome in ("advanced", "current") else max(1, self.state.get("held", 0) + (not again))
            stuck = self.state["stuck"] = 0 if not self.state["held"] else self.state.get("stuck", 0) + (not waiting and not again)
            if stuck >= self.cfg.ask_after_nights or self.state["held"] >= self.cfg.ask_after_waiting:
                asked.append(f"{self.state['held']} nights without an update: {reason}")
                outcome = "asked"
            asked += self.tell
            cur = self.state["current"]
            report = {"night": self.night, "outcome": outcome, "reason": reason, "base": cur["base"],
                      "commit": cur["commit"], "patches": {n: self.patches.get(n, "kept") for n in self.state["original"]},
                      "asked": asked, "notes": self.notes, "try_again": self.refused, "spend_usd": round(self.spend, 4),
                      "seconds": round(time.time() - t0, 1), "events": self.log.events}
            self.save()
            write_json(self.cfg.state / "nights" / f"{self.night}.json", report)
            self.log("done", outcome=outcome, reason=reason)
            self.tidy()
            return report

    def advance(self) -> tuple[str, str]:
        cur = self.state["current"]
        self.refresh_duty(Path(cur["release"]))
        tip = self.repo.fetch(self.cfg.upstream_url, self.cfg.upstream_branch)
        steps = self.repo.first_parents(cur["base"], tip)
        self.log("fetched", tip=tip[:12], new_commits=len(steps))
        if not steps:
            return "current", "upstream has nothing new"
        self.not_again(tip)
        self.release_probes()
        try:
            tree = self.build(tip)
        except GiveUp as e:
            self.count_probes(e)
            self.log("tip_rejected", reason=str(e))
            tree, tip = self.fall_back(steps, e)
            self.not_again(tip)
        self.switch(tree, tip)
        return "advanced", "" if tip == steps[-1] else f"stopped {len(steps) - steps.index(tip) - 1} commits below the tip: " + \
            next(n for n in self.notes if n.startswith("held back at"))

    def not_again(self, base: str) -> None:
        """A version that passed every check and then stopped working live is not installed a second time."""
        if base == self.state.get("left"):
            text = f"{base[:12]} stopped working here after the switch, and nothing newer is usable yet"
            raise GiveUp(text, [Problem("upstream", text, key="start")])

    # -- building a release ----------------------------------------------------
    def build(self, target: str, use_resolver: bool = True, tag: str = "") -> Tree:
        """Stack the patches on `target` and prove the result. Raises GiveUp."""
        cur = self.state["current"]
        path = self.cfg.state / "releases" / f"{self.night}-{target[:10]}{tag}"
        self.repo.worktree(path, target)
        touched: dict[str, str] = {}
        alive: set[str] = set()
        old = Path(cur["release"]) / ".nk" / "duty"
        if old.is_dir():
            shutil.copytree(old, path / ".nk" / "duty", dirs_exist_ok=True)
        for name, commit in self.repo.stack(cur["base"], cur["commit"]):
            before = self.repo.sha("HEAD", path)
            files = self.repo.pick(path, commit)
            solved = self.state.get("solutions", {}).get(name)
            if solved and (files or self.repo.remembered or files is None and self.repo.made_for(solved, target)):
                # answered before, on another build of this or a held night. rerere knows only the conflicts themselves,
                # and nothing at all of a patch that applied cleanly and had to be repaired because it no longer worked
                self.repo.git("reset", "-q", "--hard", before, cwd=path)
                if self.repo.pick(path, solved):
                    self.repo.git("reset", "-q", "--hard", before, cwd=path)
                    files = self.repo.pick(path, commit)
                else:
                    files, self.repo.remembered = None, True
            if files == []:             # only a patch without any other commit left is upstream's now
                touched[name] = "repaired" if name in alive else "absorbed"
            elif files:
                if not use_resolver:
                    raise GiveUp(f"{name} conflicts")
                if self.cfg.data and self.cfg.rehearse_start:       # no work on a version that cannot run anyway
                    alone = self.upstream_fails(target)
                    if alone and self.pure_is_fair():
                        raise GiveUp(f"upstream itself fails: {alone.text.splitlines()[0]}",
                                     [Problem("upstream", f"upstream itself fails: {alone.text}", key=alone.kind)])
                self.resolve(path, target, name, commit, files)
                touched[name] = "repaired"
            elif self.repo.remembered:
                touched[name] = "repaired"
            if files != []:
                alive.add(name)
                if touched.get(name) == "absorbed":
                    touched[name] = "repaired"
            self.repo.label(path, name)
            if files:
                self.remember(name, self.repo.sha("HEAD", path))
        tree = Tree(path, self.repo.sha("HEAD", path))
        self.log("stacked", target=target[:12], touched=touched or "nothing")
        last, self.good = None, {}
        for attempt in range(self.cfg.resolver_tries + 1):
            problems = self.verify(tree, target, set(touched), use_resolver, use_resolver and attempt < self.cfg.resolver_tries)
            if not problems:
                self.patches = touched
                return tree
            for p in problems:
                self.log("problem", kind=p.kind, patch=p.patch or "-", key=p.key, detail=p.text[-1500:])
            if any(p.kind == "upstream" for p in problems):
                raise GiveUp(next(p.text.splitlines()[0] for p in problems if p.kind == "upstream"), problems)
            if use_resolver and attempt == self.cfg.resolver_tries:
                for p in problems:                      # do not start from a dead end tomorrow
                    self.state.get("solutions", {}).pop(p.patch, None)
            if not use_resolver or attempt == self.cfg.resolver_tries or not self.cfg.resolver:
                raise GiveUp(f"{problems[0].patch}: {problems[0].kind} check fails ({problems[0].key})", problems)
            same = {(p.kind, p.key) for p in problems}
            if last == same and attempt > 1:
                raise GiveUp(f"{problems[0].patch}: repair makes no progress ({problems[0].key})", problems)
            last = same
            if any(p.kind == "probing" for p in problems):
                self.good = {"commit": tree.commit, "touched": dict(touched), "solutions": dict(self.state.get("solutions", {})),
                             "tests": {p.key: (path / p.key).read_bytes() for p in problems}}
            for name in dict.fromkeys(p.patch for p in problems):
                try:
                    self.repair(tree, target, name, [p for p in problems if p.patch == name])
                    why = self.notes[-1] if "NOT PROMISED" in self.notes[-1] else ""
                except GiveUp as e:         # the model or the money failed, which says nothing about the version
                    if not self.good:
                        raise
                    if self.deadline - time.time() < 240:       # it is proved and nobody had time for it: not tonight
                        raise GiveUp(str(e), problems)
                    why = str(e)
                if why and self.good:
                    self.drop_probes(path, touched, why)
                    last = None
                    break
                touched[name] = "repaired"
                for f, text in self.good.get("tests", {}).items():
                    (path / f).write_bytes(text)        # the repair must meet the test, not the other way round
            tree = Tree(path, self.repo.sha("HEAD", path))
        raise GiveUp("not reached")

    def remember(self, name: str, commit: str) -> None:
        self.state.setdefault("solutions", {})[name] = commit
        self.repo.git("update-ref", f"refs/nightkeep/solution/{name}", commit)
        self.save()

    def budget(self) -> float:
        left = self.deadline - time.time()
        if left < 240:
            raise GiveUp("the night is over")
        return min(self.cfg.resolver_timeout, left - 180)

    def test_hint(self) -> str:
        return ("- You can run tests: ./.nk/test <test files>   (duty tests are in .nk/duty/<patch>/; they say what the "
                "owner needs from the patch. Change one only if upstream changed an interface it uses.)\n")

    def give_tools(self, path: Path, old: Path | None = None) -> None:
        """A test command inside the checkout, so that the resolver needs no other shell access."""
        nk = path / ".nk"
        nk.mkdir(exist_ok=True)
        q = "'" + "'\\''".join(self.cfg.test.split("'")) + "'"
        d = "'" + "'\\''".join((self.cfg.duty_test or self.cfg.test).split("'")) + "'"
        (nk / "test").write_text(
            "#!/bin/bash\ncd \"$(dirname \"$0\")/..\"\n" + (
                f"if [ \"$1\" = --old ]; then shift; here=\"$PWD\"; cd '{old}'; trap 'rm -rf .nk/probing' EXIT\n"
                "rm -rf .nk/probing; cp -r \"$here/.nk/probing\" .nk/; fi\n" if old else "") + f"export NK_RELEASE=\"$PWD\" NK_TMP=\"$(mktemp -d)\" NK_ROOT={str(self.cfg.root)!r}\n"
            f"case \"$*\" in *.nk/duty*|*.nk/probing*) NK_TESTS=\"$*\" bash -c {d};; *) NK_TESTS=\"$*\" bash -c {q};; esac 2>&1 | tail -n 120\n")
        (nk / "test").chmod(0o755)

    def ask_model(self, path: Path, name: str, task: str, what: str) -> None:
        if not self.cfg.resolver:
            raise GiveUp(f"{name}: {what}, and no resolver is configured")
        left = self.cfg.night_usd - self.spend
        if left < min(0.25, self.cfg.night_usd):
            raise GiveUp(f"{name}: {what}, and tonight's budget is used up")
        self.give_tools(path)
        head = self.repo.sha("HEAD", path)
        mine = [c for n, c in self.repo.stack(self.state["current"]["base"], self.state["current"]["commit"]) if n == name]
        own = {f for c in [*mine, self.state["original"].get(name)] if c for f in self.repo.patch_files(c)}
        self.put_back(path, name, own, "before")
        r, cost, summary = resolver.call(self.cfg, path, task, self.budget(), left)
        if r.timed_out and not cost:
            cost = left             # cut off before it could name its price: count the most it was allowed to spend
        self.spend += cost
        self.log("resolver", patch=name, why=what, ok=r.ok, seconds=round(r.seconds), usd=round(cost, 3), summary=summary)
        if self.repo.sha("HEAD", path) != head:
            self.repo.git("reset", "-q", "--soft", head, cwd=path)
        self.put_back(path, name, own, "during")
        said = summary or r.tail(200).strip()
        if not r.ok and not r.timed_out and (not cost and r.seconds < 60 or resolver.LIMIT.search(said)):
            self.refused = said
        if not r.ok:
            raise GiveUp(f"{name}: the resolver failed ({'time' if r.timed_out else said})")
        self.notes.append(f"{name}: {summary}")

    def put_back(self, path: Path, name: str, own: set[str], when: str) -> None:
        if gone := self.repo.put_back(path, own):
            self.log("put_back", patch=name, when=f"{when} the repair", count=len(gone), files=gone[:20])

    def resolve(self, path: Path, target: str, name: str, commit: str, files: list[str]) -> None:
        gone = self.repo.drop_deleted(path)
        self.log("conflict", patch=name, files=files, deleted_upstream=gone)
        self.checks.prepare(Tree(path, target))
        task = resolver.conflict_task(self.repo, name, self.state["original"].get(name, commit), commit, files, gone,
                                      self.state["current"]["base"], target, self.test_hint())
        known = self.repo.untracked(path)
        for _ in range(2):
            self.ask_model(path, name, task, "conflict")
            left = resolver.markers(path, files)
            if not left:
                self.repo.finish_pick(path, known)
                return
            task += "\nYour last try left conflict markers in: " + ", ".join(left) + "\n"
        raise GiveUp(f"{name}: conflict markers left in {left}")

    def repair(self, tree: Tree, target: str, name: str, problems: list[Problem]) -> None:
        carried = next((c for n, c in reversed(self.repo.stack(target, tree.commit)) if n == name), "")
        evidence = "\n\n".join(f"[{p.kind}] {p.key}\n{p.text}" for p in problems)
        task = resolver.repair_task(self.repo, name, self.state["original"].get(name, carried), carried, evidence,
                                    self.state["current"]["base"], target, self.test_hint())
        known = self.repo.untracked(tree.path)
        self.ask_model(tree.path, name, task, problems[0].kind)
        self.repo.fold(tree.path, target, name, known)
        mine = [c for n, c in self.repo.stack(target, self.repo.sha("HEAD", tree.path)) if n == name]
        if len(mine) == 1:
            self.remember(name, mine[0])

    # -- proof -------------------------------------------------------------
    def pure_tree(self, target: str) -> Tree:
        """Untouched upstream at `target`, for comparison."""
        if not self.pure or self.pure.commit != target:
            path = self.cfg.state / "pure"
            self.repo.worktree(path, target)
            self.pure = Tree(path, target)
            self.checks.prepare(self.pure)
        return self.pure

    def verify(self, tree: Tree, target: str, touched: set[str], last_look: bool = False, probe: bool = False) -> list[Problem]:
        c, repo = self.checks, self.repo
        stack = repo.stack(target, tree.commit)
        names = list(dict.fromkeys(n for n, _ in stack))
        if not c.prepare(tree).ok:
            if not c.prepare(self.pure_tree(target)).ok:
                return [Problem("upstream", "upstream's dependencies do not install\n" + tree.setup.tail())]
            said = tree.setup.tail(6000)
            guilty = [n for n in reversed(names) if any(f in said for m, k in stack if m == n for f in repo.patch_files(k))]
            return [Problem("setup", said, (guilty or names[::-1])[0], "install")]
        files = {n: sorted({f for m, k in stack if m == n for f in repo.patch_files(k)}) for n in names}

        def owner(path: str) -> str:
            return next((n for n in reversed(names) if any(path.endswith(f) or f.endswith(path) for f in files[n])), "")

        own: dict[str, set[str]] = {n: c.added_tests(self.state["original"][n]) if n in self.state["original"] else set()
                                    for n in names}
        suite = sorted({f for n in names for f in files[n] if c.is_test(f)} | set(self.cfg.critical_tests))
        duty = tree.path / ".nk" / "duty"
        duties, promises = {}, {}
        for n in names if self.cfg.duty_test else ():
            first, later = self.duty_files(duty, n)
            eager = n in touched or n in self.doubtful
            if fs := first + (later if eager else []):
                duties[n] = fs
            if later and not eager:
                promises[n] = later
        clear = threading.Event()
        with ThreadPoolExecutor(3) as pool, ThreadPoolExecutor(3) as later_pool:
            trial = pool.submit(self.rehearse, tree, target, names, owner)
            lint, tests = pool.submit(c.lint, tree), pool.submit(c.tests, tree, suite)
            jobs = {n: later_pool.submit(c.tests, tree, fs, True, clear) for n, fs in duties.items()}
            failed = tests.result()
            if any({k.split("::")[-1], k.split("::")[-1].split("[")[0].split(" ")[0]} & own[n] for k in failed for n in names):
                wait(jobs.values(), 60)     # a patch is broken for sure: no need to see every way in which it shows
                clear.set()
            broken = {n: job.result() for n, job in jobs.items()}
            if clear.is_set():              # what was cut off says nothing about its patch
                broken = {n: {k: v for k, v in r.items() if "::" in k} for n, r in broken.items()}
            broken = {k: v for r in broken.values() for k, v in r.items()}
            trial, ours = trial.result(), lint.result()
        self.log("checked", test_files=len(suite), failed=len(failed), duty_failed=len(broken), rehearsal="bad" if trial else "ok")
        # 1. the real service on a copy of the real data. If upstream alone fails too, no patch is to blame
        if any(p.kind == "upstream" for p in trial):
            return trial
        for p in trial:
            if p.key == "stack":    # plain upstream is no yardstick here, so go by the patches' own tests
                if not failed and not broken:
                    p.kind, p.text = "upstream", "the new version fails the rehearsal, while the patches' tests pass\n" + p.text
                    return trial
                p.patch = next((n for n in names for k in broken if f"duty/{n}/" in k), names[-1])
        found: list[Problem] = []
        # 2. names, imports and arguments that do not exist, although nothing conflicted
        if ours:
            theirs = c.lint(self.pure_tree(target))
            for key in ours.keys() - theirs.keys():
                who = owner(key.split(":")[0]) or owner_by_word(key, stack, repo)
                if who:
                    found.append(Problem("names", ours[key], who, key[:160]))
        # 3. every test a patch brought is still there and passes
        for n in names:
            here = c.test_names("\n".join((tree.path / f).read_text(errors="replace") for f in files[n]
                                          if c.is_test(f) and (tree.path / f).exists()))
            if own[n] - here:
                found.append(Problem("test", "Tests of the patch are gone: " + ", ".join(sorted(own[n] - here)), n,
                                     "missing tests"))
        found += self.judge_tests(failed, own, owner, tree, target)
        # 4. duty tests: what each patch is for, at the level a user would notice
        for k, text in broken.items():
            who = next((n for n in names if f"duty/{n}/" in k or k.endswith(f"duty/{n}")), names[-1])
            found.append(Problem("duty", text, who, k))
        # 5. patched code that nothing calls any more
        changed = {n: {s for m, k in stack if m == n for s in c.symbols(k)} for n in names}
        every = set().union(*changed.values())
        now = c.uses(tree, every)
        gone = {s for s in every if not now[s]}
        gone &= {s for s, k in c.uses(Tree(Path(self.state["current"]["release"]), ""), gone).items() if k}
        for n, s in ((n, s) for n in names for s in sorted(changed[n] & gone) if (n, s) not in self.told):
            self.told.add((n, s))   # say it once; after that the tests decide
            found.append(Problem("unused", f"The patch changes or adds '{s}', but no code outside the tests uses it any "
                                 "more in this version. Find where upstream does this job now and make the patch "
                                 "effective there.", n, s))
        found += trial
        if found:
            return found
        # 6. a test that also passes without the patch proves nothing
        for n in self.pass_without(tree, target, sorted(touched & set(names)), files):
            if self.patches_tests_changed(tree, target, n):
                return [Problem("test", "The patch's tests now also pass on upstream without the patch, so they no "
                                "longer prove it works. Restore what the original tests demand.", n, "toothless tests")]
            self.notes.append(f"{n}: upstream seems to do this itself now")
        # 7. everything is fine: does upstream break a promise in a way that no test knows?
        if probe and (found := self.probe(tree, target, stack)):
            return found
        # 8. now it has to stay fine for a while. Meanwhile, the many slower tests of the promises
        if not last_look:
            return []
        if self.deadline - time.time() < 60:    # tomorrow it goes faster: the repairs are remembered
            raise GiveUp("the night is over")
        stay = min(self.cfg.rehearse_seconds, max(60.0, self.deadline - time.time() - 300))
        tree.cut.clear()
        with ThreadPoolExecutor(4) as pool:
            trial = pool.submit(self.rehearse, tree, target, names, owner, stay) if stay > 0 else None
            jobs = {n: pool.submit(c.tests, tree, fs, True) for n, fs in promises.items()}
            for job in as_completed(jobs.values()):
                if job.result():
                    tree.cut.set()         # no need to wait for the rest of the trial
            trial = trial.result() if trial else []
        for p in trial:
            if p.key == "stack":
                p.kind = "upstream"
        if any(p.kind == "upstream" for p in trial):
            return trial
        for n, job in jobs.items():
            found += [Problem("duty", text, n, k) for k, text in job.result().items()]
        self.doubtful |= {p.patch for p in found}
        if promises:
            self.log("promises_checked", patches=len(promises), broken=sorted({p.patch for p in found}) or "none")
        return found + trial

    # -- promises that no test covers: see probing.py -----------------------------
    def probe(self, tree: Tree, target: str, stack: list[tuple[str, str]]) -> list[Problem]:
        """Have a model look at the patches that upstream came near to. An extra: whatever goes wrong here, the night goes on."""
        cfg, cur = self.cfg, self.state["current"]
        old, duty, safe = Tree(Path(cur["release"]), cur["commit"]), tree.path / ".nk" / "duty", cfg.state / "tmp" / "duty"
        end = min(time.time() + cfg.probe_seconds, self.deadline - cfg.rehearse_seconds - 500)
        if end - time.time() < 150:     # a short look costs the long trial some of its time, but leaves it five minutes
            end = min(time.time() + 150, cfg.probe_seconds + time.time(), self.deadline - 300 - min(300, cfg.rehearse_seconds))
        if self.probe_off or end - time.time() < 60:
            self.log("not_probed", why="switched off or refused" if self.probe_off else "no time left")
            return []
        found: list[Problem] = []
        known = self.repo.untracked(tree.path)
        shutil.rmtree(safe, ignore_errors=True)
        try:
            shutil.copytree(duty, safe) if duty.is_dir() else safe.mkdir(parents=True)
        except OSError as e:        # nothing has been touched yet
            self.log("probe_error", error=str(e))
            return []
        try:
            since = {n: self.not_looked_since(n) for n, _ in stack}
            near = []
            for base in dict.fromkeys(v["base"] for v in since.values()):
                part = [(n, k) for n, k in stack if since[n]["base"] == base]
                near += probing.nearest(self.repo, self.checks, tree, part, base, target)
            near.sort(key=lambda n: (since[n.patch] is cur, -n.score))      # what was left over comes first
            self.near = {n.patch for n in near}
            self.log("near", patches={n.patch: round(n.score, 1) for n in near} or "none",
                     left_over=sorted(n for n in self.near if since[n] is not cur) or "none")
            for n in near:
                usd = min(cfg.probe_usd / 2, cfg.probe_usd - self.probe_spend, cfg.night_usd - self.spend - 1)    # 1: for a repair
                if self.probe_off or usd < 0.15 or end - time.time() < 45:
                    break
                if n.patch not in self.probed:
                    self.probed.add(n.patch)
                    was = since[n.patch]
                    found += self.probe_one(Tree(Path(was["release"]), was["commit"]), tree, target, n, was["base"], usd, end - time.time())
        except Exception as e:
            self.log("probe_error", error=f"{type(e).__name__}: {e}")
        finally:
            self.repo.git("reset", "-q", "--hard", tree.commit, cwd=tree.path)
            for f in self.repo.untracked(tree.path) - known:
                (tree.path / f).unlink(missing_ok=True)
            shutil.rmtree(tree.path / ".nk" / "probing", ignore_errors=True)
            shutil.rmtree(duty, ignore_errors=True)
            shutil.copytree(safe, duty)
        for p in found:         # from now on it runs every night, here and in every other version built from today's
            for home in (old.path, tree.path):
                (home / p.key).parent.mkdir(parents=True, exist_ok=True)
                (home / p.key).write_bytes(p.test)
        return found

    def not_looked_since(self, patch: str) -> dict:
        """The version up to which the patch has been looked at. Usually today's; an older one, as long as it is on the
        disk, if there was no time or money for it on the night after that one."""
        was = self.state.get("not_looked_since", {}).get(patch)
        return was if was and Path(was["release"]).is_dir() else self.state["current"]

    def carry_over(self, names: list[str]) -> None:
        """A version goes live. Remember which patches nobody has looked at since when."""
        if self.cfg.probe_usd and self.cfg.resolver and self.cfg.duty_test:
            self.state["not_looked_since"] = {
                n: {k: v for k, v in self.not_looked_since(n).items() if k in ("release", "commit", "base")}
                for n in names if n not in self.looked and (self.near is None or n in self.near)}

    def probe_one(self, old: Tree, tree: Tree, target: str, near: probing.Near, base: str, usd: float, seconds: float) -> list[Problem]:
        folder = tree.path / ".nk" / "probing"
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(self.cfg.state / "tmp" / "duty", folder)
        file = probing.file_name(folder / near.patch, self.night)
        (folder / near.patch).mkdir(exist_ok=True)
        self.give_tools(tree.path, old.path)
        task = resolver.probe_task(self.repo, near.patch, self.state["original"][near.patch], near,
                                   f".nk/probing/{near.patch}/{file}", base, target)
        r, cost, summary = resolver.call(self.cfg, tree.path, task, seconds, usd)
        cost = cost or (usd if r.timed_out else 0)
        self.spend, self.probe_spend = self.spend + cost, self.probe_spend + cost
        self.probe_off = not r.ok and not cost              # it did not even start: do not ask again tonight
        self.looked |= {near.patch} if r.ok else set()
        written = folder / near.patch / file
        text = written.read_bytes() if written.is_file() else b""
        self.repo.git("reset", "-q", "--hard", tree.commit, cwd=tree.path)
        why, out = probing.judge(self.checks, old, tree, self.pure_tree(target), near.patch, file, text) if text else ("no test", "")
        self.log("probed", patch=near.patch, ok=r.ok, usd=round(cost, 3), seconds=round(r.seconds), summary=summary[:600],
                 verdict=why or "evidence", detail=out[-1500:])
        if why:
            return []
        self.notes.append(f"{near.patch}: tonight's upstream breaks a promise that no test covered. {summary}")
        return [Problem("probing", f"{resolver.DOUBT}\nWhat its author says: {summary}\n\n{out[-6000:]}", near.patch,
                        f".nk/duty/{near.patch}/{file}", test=text)]

    def drop_probes(self, path: Path, touched: dict[str, str], why: str) -> None:
        """Go on with the version that was fine but for the probe. The test is put aside for the owner to look at."""
        good, self.good, self.refused = self.good, {}, ""
        self.repo.git("reset", "-q", "--hard", good["commit"], cwd=path)
        touched.clear()
        touched.update(good["touched"])
        self.state["solutions"] = good["solutions"]
        self.put_aside(good["tests"], [path, Path(self.state["current"]["release"])], why)

    def put_aside(self, tests, homes: list[Path], why: str) -> None:
        for f in tests:
            to = self.cfg.state / "probing" / Path(f).relative_to(".nk/duty")
            to.parent.mkdir(parents=True, exist_ok=True)
            for home in homes:
                if (home / f).is_file():
                    shutil.move(home / f, to)
            self.log("probe_put_aside", test=str(to), why=why)
            self.notes.append(f"a test that found a broken promise was put aside: {to}. {why}")

    def count_probes(self, e: GiveUp) -> None:
        import re
        for p in e.problems:
            if m := re.search(r"duty/([^:]*probing_[^:]*)", p.key):
                nights = self.state.setdefault("probing", {}).setdefault(m.group(1), [])
                nights += [self.night] if self.night not in nights else []

    def release_probes(self) -> None:
        """A model wrote these tests and no person has read them, so none may hold up updates for long."""
        for f, nights in list(self.state.get("probing", {}).items()):
            if len(set(nights) - {self.night}) >= self.cfg.ask_after_nights:
                del self.state["probing"][f]
                self.probed.add(f.split("/")[0])        # or the same thing is found again at once
                self.put_aside([f".nk/duty/{f}"], [Path(self.state["current"]["release"])], f"it held back updates on {len(nights)} nights")
                self.tell.append(f"{self.notes[-1]} The update goes on without it. If the promise matters to you, copy the "
                                 "test into your duty folder; it then decides like your own.")

    @staticmethod
    def duty_files(duty: Path, name: str) -> tuple[list[str], list[str]]:
        """(what to run first, the tests of the promises). Folders are run whole unless they hold both."""
        here = duty / name
        if not here.is_dir():
            return [], []
        files = [p for p in here.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        later = [p for p in files if "promises" in p.name]
        if not later:
            return [f".nk/duty/{name}"], []
        first = [p for p in files if p not in later and "test" in p.name]
        return tuple([f".nk/duty/{name}/{p.relative_to(here)}" for p in sorted(ps)] for ps in (first, later))

    def judge_tests(self, failed, own, owner, tree, target) -> list[Problem]:
        if not failed:
            return []
        found, open_ = [], {}
        for k, text in failed.items():
            name = k.split("::")[-1]        # a sentence in JavaScript; in pytest it may carry parameters
            who = next((n for n, tests in own.items() if {name, name.split("[")[0].split(" ")[0]} & tests), "")
            if who:
                found.append(Problem("test", text, who, k))
            else:
                open_[k] = text
        if open_:
            also = self.checks.tests(self.pure_tree(target), sorted({k.split("::")[0] for k in open_}))
            for k, text in open_.items():
                if k not in also:
                    who = owner(k.split("::")[0]) or next(reversed(own))
                    found.append(Problem("test", text, who, k))
                elif k.split("::")[0] in self.cfg.critical_tests and k not in self.state.get("known_red", []):
                    before = self.checks.tests(Tree(Path(self.state["current"]["release"]), "", ), [k.split("::")[0]])
                    if k in before:
                        self.state.setdefault("known_red", []).append(k)
                    else:
                        found.append(Problem("upstream", f"upstream broke {k}\n{text}", key=k))
        return found

    def patches_tests_changed(self, tree: Tree, target: str, name: str) -> bool:
        """Did tonight's repair touch the patch's tests?"""
        def shape(stack):
            ids = []
            for n, c in stack:
                tests = [f for f in self.repo.patch_files(c) if self.checks.is_test(f)]
                if n == name and tests:
                    ids += [ln for ln in self.repo.git("diff", "-U0", f"{c}^", c, "--", *tests).splitlines()
                            if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))]
            return ids
        cur = self.state["current"]
        return shape(self.repo.stack(target, tree.commit)) != shape(self.repo.stack(cur["base"], cur["commit"]))

    def pass_without(self, tree: Tree, target: str, names: list[str], files: dict[str, list[str]]) -> list[str]:
        """Those of `names` whose tests all pass on upstream without any patch. One run for all: repairs come in bunches."""
        source = tree.path / ".nk" / "duty"
        tests = {n: [f for f in files[n] if self.checks.is_test(f)] for n in names}
        names = [n for n in names if tests[n] or (source / n).is_dir()]
        if not names:
            return []
        pure = self.pure_tree(target)

        def same(key: str, file: str) -> bool:
            key = key.split("::")[0]
            return key.endswith(file) or file.endswith(key)

        def fails(n: str) -> bool:
            first, later = self.duty_files(source, n)
            return bool(self.checks.tests(pure, first or later, duty=True))
        try:
            for f in {f for n in names for f in tests[n]}:
                if (tree.path / f).exists():
                    (pure.path / f).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(tree.path / f, pure.path / f)
            failed = self.checks.tests(pure, sorted({f for n in names for f in tests[n]}))
            good = {n for n in names if not any(same(k, f) for k in failed for f in tests[n])}
            if any(not any(same(k, f) for n in names for f in tests[n]) for k in failed):   # it does not say which file
                good = {n for n in good if not self.checks.tests(pure, tests[n])}
            with_duty = [n for n in names if n in good and (source / n).is_dir()]
            if with_duty:
                shutil.copytree(source, pure.path / ".nk" / "duty", dirs_exist_ok=True)
                with ThreadPoolExecutor(3) as pool:
                    good -= {n for n, bad in zip(with_duty, pool.map(fails, with_duty)) if bad}
            return [n for n in names if n in good]
        finally:
            self.repo.git("checkout", "-q", "--force", target, cwd=pure.path)
            self.repo.git("clean", "-qfd", cwd=pure.path)

    def compare(self, old: Path, new: Path, use=None) -> dict[str, int]:
        c = self.cfg
        return data.compare(old, new, c.copy_exclude, c.ignore_tables, c.guard_files, use)

    # -- rehearsal ------------------------------------------------------------
    def normal_changes(self, again: bool = False, stay: float = 0) -> dict[str, int]:
        """What the version running today changes by itself on a copy.

        Carried from release to release; measured afresh to confirm an alarm, at most once a night.
        """
        cur = self.state["current"]
        with self.control_lock:
            if "normal" not in cur or (again and self.measured < stay):
                before, after = self.checks.copy_data("before"), self.checks.copy_data("control")
                bad = self.checks.service(Tree(Path(cur["release"]), cur["commit"]), after, self.checks.port("control"), stay)
                if bad:
                    raise Stop("the version running now fails its own rehearsal, so nothing can be compared:\n" + bad.text)
                self.use = data.Use()
                cur["normal"] = {**cur.get("normal", {}), **self.compare(before, after, self.use)}
                self.use.learn = False
                self.measured = stay
        return cur["normal"]

    def rehearse_once(self, tree: Tree, slot: str, stay: float = 0) -> Problem | None:
        cfg = self.cfg
        before, after = self.checks.copy_data("before"), self.checks.copy_data(slot)
        bad = self.checks.service(tree, after, self.checks.port(slot), stay)
        if bad:
            return bad
        found = self.compare(before, after)
        lost = data.harm(found, self.normal_changes())
        if lost:
            normal = self.normal_changes(again=True, stay=stay)
            lost = data.harm(self.compare(before, after, self.use), normal)
        if lost:
            text = "\n".join(f"  {k}: {n}" for k, n in list(lost.items())[:40])
            return Problem("data", "Data that existed before is lost or changed after the update:\n" + text,
                           key=next(iter(lost)))
        return None

    def rehearse(self, tree: Tree, target: str, names: list[str], owner, stay: float = 0) -> list[Problem]:
        cfg = self.cfg
        if not (cfg.data and cfg.rehearse_start):
            return []
        bad = self.rehearse_once(tree, "after", stay)
        if bad:
            if stay:        # plain upstream gets as long as it took here, with room to spare
                self.stay, self.fair = min(stay, 2 * bad.after + 30) if bad.after else stay, None
            self.log("rehearsal_failed", why=bad.kind, detail=bad.text[-1500:])
            alone = self.upstream_fails(target) if self.fair is not False else None
            if alone and self.pure_is_fair():
                return [Problem("upstream", f"upstream itself fails: {alone.text}", key=alone.kind)]
            if self.fair is False:
                return [Problem(bad.kind, bad.text, key="stack")]
            import re
            seen = [owner(f) for f in re.findall(r"[\w./-]+\.\w+", bad.text)]
            bad.patch = next((s for s in reversed(seen) if s), names[-1])
            return [bad]
        if stay:
            return []
        # can the version we would go back to live with the new data?
        cur = self.state["current"]
        back = self.checks.service(Tree(Path(cur["release"]), cur["commit"]), cfg.state / "rehearsal" / "after",
                                   self.checks.port("after"))
        tree.cache["reversible"] = back is None
        self.log("way_back", keeps_new_data=back is None)
        return []

    def pure_is_fair(self) -> bool:
        """The data or the probe may need the owner's patches. Then plain upstream fails in every version and says
        nothing about tonight's: ask whether it works at the base that runs well today."""
        if self.fair is None:
            self.fair = self.upstream_fails(self.state["current"]["base"]) is None
            self.log("pure_control", works_at_todays_base=self.fair)
        return self.fair

    def upstream_fails(self, commit: str) -> Problem | None:
        """Does untouched upstream at `commit` fail the rehearsal? Asked once per commit and night."""
        asked = (commit, self.stay)
        if asked not in self.alone:
            tree = self.pure_tree(commit)
            self.alone[asked] = self.rehearse_once(tree, "pure", self.stay) if tree.setup.ok else Problem("setup", tree.setup.tail())
            if self.alone[asked]:
                self.log("upstream_fails", commit=commit[:12], kind=self.alone[asked].kind,
                         detail=self.alone[asked].text[-1500:])
        return self.alone[asked]

    # -- the newest version that works -------------------------------------------
    def fall_back(self, steps: list[str], why: GiveUp) -> tuple[Tree, str]:
        """Bisect to the last good upstream commit and build there."""
        if self.deadline - time.time() < 60:
            raise why
        upstream = next((p for p in why.problems if p.kind == "upstream"), None)
        patchy = [p for p in why.problems if p.patch]

        def bad(commit: str) -> bool:
            if upstream and upstream.key in ("setup", "start", "data"):
                return self.upstream_fails(commit) is not None
            if upstream and "::" in upstream.key:
                return bool(self.checks.tests(self.pure_tree(commit), [upstream.key.split("::")[0]]))
            try:
                self.build(commit, use_resolver=False, tag="-try")
                return False
            except GiveUp:
                return True

        lo, hi = -1, len(steps) - 1           # steps[lo] works (-1 = tonight's base), steps[hi] does not
        limit = self.deadline - 600

        def look(at: int) -> bool:
            wrong = bad(steps[at])
            self.log("bisect", commit=steps[at][:12], bad=wrong, left=hi - lo)
            return wrong

        known = steps.index(self.state["bad_upstream"]) if self.state.get("bad_upstream") in steps else hi
        if known < hi and look(known):      # still what we found another night, unless it was repaired since
            top, hi = hi, known
            for at in sorted({known + (top - known) * part // 4 for part in (3, 2, 1)} - {known, top}, reverse=True):
                if time.time() > limit:
                    break
                if not look(at):            # repaired, and then broken again by something newer
                    lo, hi = at, top
                    break
                top = at
            else:
                if known:
                    lo, hi = (lo, known - 1) if look(known - 1) else (known - 1, hi)
        elif known < hi:
            lo = known
        while hi - lo > 1 and time.time() < limit:
            mid = (lo + hi) // 2
            lo, hi = (lo, mid) if look(mid) else (mid, hi)
        subject = self.repo.git("log", "-1", "--format=%h %s", steps[hi])
        if hi - lo == 1:
            self.state["bad_upstream"] = steps[hi]
        elif lo < 0 and self.state.get("bad_upstream") in steps[:hi]:      # still the one we found another night
            subject = self.repo.git("log", "-1", "--format=%h %s", self.state["bad_upstream"])
        self.log("culprit", commit=subject, exact=hi - lo == 1)
        self.notes.append(f"held back at '{subject}': {why}")
        if lo < 0:
            raise GiveUp(f"nothing newer works; first bad commit: {subject}; {why}", why.problems)
        if patchy and not upstream:
            self.state["culprit"] = subject
        return self.build(steps[lo], use_resolver=True), steps[lo]

    # -- switching over and going back ------------------------------------------
    def service_cmd(self, which: str) -> None:
        r = run(getattr(self.cfg, which), cwd=self.cfg.root, env=self.cfg.env(), timeout=120) if which == "stop" or \
            which == "start" else None
        if r is not None and not r.ok:
            self.log(which + "_failed", output=r.tail(300))

    def healthy(self, seconds: float) -> bool:
        end = time.time() + seconds
        while time.time() < end:
            if run(self.cfg.probe, cwd=self.cfg.root, env=self.cfg.env(),
                   timeout=max(5, min(45, end - time.time()))).ok:
                return True
            time.sleep(0.5)
        return False

    def switch(self, tree: Tree, base: str) -> None:
        cfg, cur = self.cfg, self.state["current"]
        if gone := self.repo.put_back(tree.path, set()):       # tests ran in this folder
            self.log("put_back", when="before the switch", count=len(gone), files=gone[:20])
        self.repo.git("update-ref", f"refs/nightkeep/release/{self.night}", tree.commit)
        snap = cfg.state / "snapshots" / self.night
        self.state["switching"] = {"to": str(tree.path), "snapshot": str(snap), "stage": "stopping",
                                   "keeps_new_data": bool(tree.cache.get("reversible"))}
        self.save()
        t0 = time.time()
        self.service_cmd("stop")
        crash_point("after_stop")
        if cfg.data:
            data.copy(cfg.data, snap, cfg.copy_exclude, cfg.copy_link)
        crash_point("after_snapshot")
        self.state["switching"]["stage"] = "new"
        self.save()
        point(cfg.app, tree.path)
        crash_point("after_point")
        self.service_cmd("start")
        crash_point("after_start")
        ok = self.healthy(cfg.start_timeout)
        crash_point("after_healthy")
        down = time.time() - t0
        why = f"no healthy answer within {cfg.start_timeout} s"
        if ok and cfg.soak_seconds:
            time.sleep(cfg.soak_seconds)
            ok, why = self.healthy(20), "stopped answering during the first minutes"
        if ok and cfg.data:
            def lost_live():
                return data.serious(data.harm(self.compare(snap, cfg.data), cur.get("normal", {})))
            lost = lost_live()
            if lost:                            # not a file caught while it was being written
                time.sleep(3)
                again = lost_live()
                lost = {k: n for k, n in again.items() if k in lost}
            ok, why = not lost, f"live data lost: {lost}"
        if not ok:
            self.log("unhealthy", why=why)
            self.undo()
            raise GiveUp(f"undone after the switch: {why}")
        self.state["previous"] = {k: v for k, v in cur.items() if k != "normal"}
        self.carry_over(list(self.state["original"]))
        self.state["current"] = {"release": str(tree.path), "commit": tree.commit, "base": base, "night": self.night,
                                 "normal": cur.get("normal", {}), "keeps_new_data": bool(tree.cache.get("reversible"))}
        del self.state["switching"]
        self.state.pop("solutions", None)       # they are in the running stack now
        self.save()
        self.repo.git("update-ref", "refs/nightkeep/release/current", tree.commit)
        self.log("switched", base=base[:12], seconds_down=round(down, 1))

    def undo(self) -> None:
        cfg, sw, cur = self.cfg, self.state["switching"], self.state["current"]
        self.service_cmd("stop")
        if cfg.data and sw["stage"] == "new":
            snap = Path(sw["snapshot"])
            lost = data.harm(self.compare(snap, cfg.data), cur.get("normal", {}))
            if lost or not sw["keeps_new_data"]:
                self.notes += data.go_back(snap, cfg.data, snap.with_name(snap.name + "-rejected"),
                                           cfg.copy_exclude, cfg.ignore_tables)
                self.log("data_restored", because=lost or "the old version cannot read the new data")
        point(cfg.app, Path(cur["release"]))
        self.service_cmd("start")
        del self.state["switching"]
        self.save()
        self.log("undone", back_to=cur["base"][:12])

    def recover(self) -> None:
        """A crash or power cut: clear git's leftovers, and in the middle of a switch go back first."""
        sweep(self.cfg.state / "rehearsal")     # a rehearsal that outlived its run would hold the port
        left = self.repo.unlock()
        if left:
            self.log("unlocked", left_by_a_killed_run=left)
        if "switching" in self.state:
            self.log("recovering", stage=self.state["switching"]["stage"])
            self.undo()

    def make_sure_it_runs(self, outcome: str, reason: str) -> tuple[str, str]:
        if "switching" in self.state:
            self.undo()
        if not self.cfg.probe or self.healthy(self.cfg.start_timeout):
            return ("undone" if reason.startswith("undone") else outcome), reason
        cur = self.state["current"]
        if "previous" not in self.state or time.time() - cur.get("restarted", 0) > 86400:   # a second time means it's the version
            self.log("restarting")
            cur["restarted"] = time.time()
            self.save()
            self.service_cmd("stop")
            self.service_cmd("start")
            if self.healthy(self.cfg.start_timeout):
                return outcome, reason
        if self.go_to_previous():
            return "undone", "the running version stopped working; went back one version"
        return "asked", "the service does not come up on any known version"

    def go_to_previous(self) -> bool:
        prev = self.state.get("previous")
        if not prev or not Path(prev["release"]).exists():
            return False
        cur = self.state["current"]
        snap = self.cfg.state / "snapshots" / cur["night"]
        self.state["current"], self.state["left"] = prev, cur["base"]
        # data the old version can read stays: a restore would undo what the owner changed since the switch
        restore = snap.exists() and not cur.get("keeps_new_data")
        self.state["switching"] = {"to": cur["release"], "snapshot": str(snap), "stage": "new" if restore else "",
                                   "keeps_new_data": False}
        self.undo()
        return self.healthy(self.cfg.start_timeout)

    def watch(self, seconds: float, every: float = 60, strikes: int = 3) -> str:
        """After a switch: probe for a while. Several misses in a row: restart once, and if that does not last, go back."""
        end, missed, said = time.time() + seconds, 0, "healthy"
        while time.time() < end:
            missed = 0 if self.healthy(30) else missed + 1
            if missed:
                self.log("missed", in_a_row=missed)
            if missed >= strikes:
                with lock(self.cfg.state / "lock"):
                    self.state = read_json(self.cfg.state / "state.json", {})     # someone may have gone back by hand meanwhile
                    said, reason = self.make_sure_it_runs("restarted", "restart helped")
                    if said == "undone":
                        said = self.watch_undid(reason)
                    self.save()
                self.log("watch_acted", outcome=said, reason=reason)
                if said != "restarted":
                    return said
                missed, end = 0, max(end, time.time() + min(seconds, 900))      # a restart is no proof
            time.sleep(min(5 if missed else every, max(0, end - time.time())))
        if said == "healthy":
            with lock(self.cfg.state / "lock"):
                self.state = read_json(self.cfg.state / "state.json", {})     # someone may have gone back by hand meanwhile
                self.state["deaths"] = 0
                self.save()
        return said

    def watch_undid(self, reason: str) -> str:
        """Correct the night's report. The same ending night after night needs a person."""
        self.state["deaths"] = self.state.get("deaths", 0) + 1
        self.state["held"] = max(1, self.state.get("held", 0))
        said = "asked" if self.state["deaths"] >= self.cfg.ask_after_nights else "undone"
        path = self.cfg.state / "nights" / f"{self.night}.json"
        report = read_json(path)
        if report:
            cur = self.state["current"]
            asked = [f"{self.state['deaths']} updates in a row stopped working after the switch"] if said == "asked" else []
            report.update(outcome=said, reason=reason, base=cur["base"], commit=cur["commit"], asked=report["asked"] + asked)
            write_json(path, report)
        return said

    def tidy(self) -> None:
        keep = {self.state["current"]["release"], self.state.get("previous", {}).get("release")}
        rels = sorted((p for p in (self.cfg.state / "releases").iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
        for p in rels[:-self.cfg.keep_releases] + [p for p in rels if p.name.endswith("-try")]:
            if str(p) not in keep and p.exists():
                self.repo.remove(p)
        snaps = self.cfg.state / "snapshots"
        if snaps.is_dir():
            for p in sorted(snaps.iterdir(), key=lambda p: p.stat().st_mtime)[:-self.cfg.keep_releases]:
                shutil.rmtree(p, ignore_errors=True)
        shutil.rmtree(self.cfg.state / "rehearsal", ignore_errors=True)


def owner_by_word(finding: str, stack, repo) -> str:
    """A finding outside the patched files: blame the patch that mentions the same name."""
    import re
    words = [w for w in re.findall(r"`(\w{4,})`", finding)]
    for name, commit in reversed(stack):
        diff = repo.git("diff", f"{commit}^", commit)
        if any(re.search(rf"\b{re.escape(w)}\b", diff) for w in words):
            return name
    return ""


def point(link: Path, to: Path) -> None:
    """Move the symlink in one step."""
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_name(link.name + ".nk-new")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(to)
    if link.is_dir() and not link.is_symlink():
        link.rename(link.with_name(f"{link.name}.before-nightkeep"))
    os.replace(tmp, link)


__all__ = ["Engine", "GiveUp", "TRAILER"]
