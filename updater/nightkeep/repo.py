"""Git work: one private clone, one worktree per release, patches as a stack of commits.

Every carried commit has a `Nightkeep-Patch: <name>` trailer. The stack of the last
good release is the starting point of the next night, so a conflict is solved once.
"""
from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

from .util import Result, Stop, run

TRAILER = "Nightkeep-Patch"


class Repo:
    def __init__(self, path: Path):
        self.path = path

    def git(self, *args, cwd=None, check=True, stdin=None) -> str:
        r = self.try_git(*args, cwd=cwd, stdin=stdin)
        if check and not r.ok:
            raise Stop(f"git {' '.join(args[:3])} failed: {r.tail(600)}")
        return r.out.rstrip("\n")

    def try_git(self, *args, cwd=None, stdin=None) -> Result:
        base = ["git", "-c", "user.name=nightkeep", "-c", "user.email=nightkeep@localhost",
                "-c", "rerere.enabled=true", "-c", "rerere.autoupdate=true", "-c", "merge.conflictStyle=diff3",
                "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-c", "commit.gpgsign=false",
                "-c", "merge.renameLimit=20000", "-c", "advice.detachedHead=false"]
        return run([*base, *args], cwd=cwd or self.path, stdin=stdin, timeout=1200)

    def create(self) -> None:
        if not (self.path / "HEAD").exists():
            self.path.mkdir(parents=True, exist_ok=True)
            run(["git", "init", "-q", "--bare", str(self.path)])

    def unlock(self) -> list[str]:
        """Clear what a killed git left behind. Only call this while holding the updater's own lock."""
        left = [p for p in self.path.rglob("*.lock") if p.is_file()] + list(self.path.glob("worktrees/*/locked"))
        if not left:
            return []
        for _ in range(60):
            if not self.busy():
                break
            time.sleep(1)
        else:
            raise Stop("another git is still working in the updater's folder")
        for p in left:
            p.unlink(missing_ok=True)
        return [str(p.relative_to(self.path)) for p in left]

    def busy(self) -> bool:
        """Does a git of an earlier, killed run still work here? (Linux; elsewhere: no)"""
        home = str(self.path.parent.resolve()) + "/"
        for p in Path("/proc").glob("[0-9]*"):
            try:
                if (p / "comm").read_text().startswith("git") and (str((p / "cwd").resolve()) + "/").startswith(home):
                    return True
            except OSError:
                pass
        return False

    def fetch(self, url: str, branch: str) -> str:
        self.git("fetch", "-q", "--no-tags", url, f"+refs/heads/{branch}:refs/nightkeep/upstream")
        return self.sha("refs/nightkeep/upstream")

    def sha(self, ref: str, cwd=None) -> str:
        return self.git("rev-parse", "--verify", ref + "^{commit}", cwd=cwd)

    def worktree(self, path: Path, commit: str) -> None:
        self.remove(path)
        self.git("worktree", "add", "-q", "--detach", "--force", "--force", str(path), commit)

    def remove(self, path: Path) -> None:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        self.git("worktree", "prune", check=False)

    # -- the patch stack ----------------------------------------------------
    def stack(self, base: str, tip: str) -> list[tuple[str, str]]:
        """[(patch name, commit)] from oldest to newest."""
        out = self.git("log", "--reverse", "--no-merges",
                       f"--format=%H%x00%(trailers:key={TRAILER},valueonly,separator=%x2C)%x00%s", f"{base}..{tip}")
        result = []
        for line in filter(None, out.splitlines()):
            sha, name, subject = line.split("\0")
            result.append((name or slug(subject), sha))
        return result

    def made_for(self, patch: str, target: str) -> bool:
        """Was this carried patch last changed on `target` or on something that `target` contains?"""
        base = self.git("log", "-1", "--format=%H", "--first-parent", "--invert-grep", f"--grep=^{TRAILER}: ", patch)
        return bool(base) and self.try_git("merge-base", "--is-ancestor", base, target).ok

    def first_parents(self, old: str, new: str) -> list[str]:
        """Upstream's own steps after `old`, oldest first."""
        return self.git("rev-list", "--reverse", "--first-parent", f"{old}..{new}").splitlines()

    def patch_files(self, commit: str) -> list[str]:
        return self.git("diff", "--name-only", "--no-renames", f"{commit}^", commit).splitlines()

    def patch_id(self, commit: str) -> str:
        diff = self.git("diff", f"{commit}^", commit)
        return (self.git("patch-id", "--stable", stdin=diff + "\n").split() or [""])[0]

    def pick(self, cwd: Path, commit: str) -> list[str] | None:
        """Cherry-pick. None = applied, [] = nothing left to apply, else the conflicted files."""
        self.remembered = False     # True = it conflicted, and rerere knew every answer
        r = self.try_git("cherry-pick", "--allow-empty", "--keep-redundant-commits", commit, cwd=cwd)
        if r.ok:
            return None if self.git("diff", "--name-only", "HEAD^", "HEAD", cwd=cwd) else []
        files = self.git("diff", "--name-only", "--diff-filter=U", cwd=cwd).splitlines()
        if files:
            return files
        if (Path(self.git("rev-parse", "--absolute-git-dir", cwd=cwd)) / "CHERRY_PICK_HEAD").exists():
            # rerere already knew the answer to every conflict
            self.git("cherry-pick", "--continue", "--no-edit", cwd=cwd) if self.staged(cwd) \
                else self.git("commit", "--allow-empty", "--no-edit", cwd=cwd)
            self.remembered = True
            return None
        raise Stop(f"cherry-pick failed: {r.tail(500)}")

    def drop_deleted(self, cwd: Path) -> list[str]:
        """Conflicted files that the new version no longer has: follow upstream and delete them."""
        stages: dict[str, set[str]] = {}
        for ln in filter(None, self.git("ls-files", "-uz", cwd=cwd).split("\0")):
            meta, name = ln.split("\t", 1)
            stages.setdefault(name, set()).add(meta.split()[2])
        gone = [f for f, s in stages.items() if s == {"1", "3"}]
        if gone:
            self.git("rm", "-q", "-f", "--", *gone, cwd=cwd)
        return gone

    def staged(self, cwd: Path) -> bool:
        return not self.try_git("diff", "--cached", "--quiet", cwd=cwd).ok

    def untracked(self, cwd: Path) -> set[str]:
        return set(filter(None, self.git("ls-files", "-z", "--others", "--exclude-standard", cwd=cwd).split("\0")))

    def put_back(self, cwd: Path, own: set[str]) -> list[str]:
        """Files that vanished from the checkout without being the patch's business, e.g. in a test run. `add` would
        make their removal part of the patch."""
        def names(*a):
            return set(filter(None, self.git(*a, cwd=cwd).split("\0")))
        gone = names("ls-files", "-z", "--deleted") - names("diff", "-z", "--name-only", "--diff-filter=U") - own
        if gone:
            self.git("checkout-index", "-q", "-f", "-z", "--stdin", cwd=cwd, stdin="\0".join(gone))
        return sorted(gone)

    def add(self, cwd: Path, known: set[str]) -> None:
        """Stage edits, and new files other than those in `known` (left by installs and test runs)."""
        self.git("add", "-u", cwd=cwd)
        new = sorted(self.untracked(cwd) - known)
        if new:
            self.git("add", "--", *new, cwd=cwd)

    def finish_pick(self, cwd: Path, known: set[str]) -> None:
        self.add(cwd, known)
        self.git("-c", "core.editor=true", "commit", "--no-edit", "--allow-empty", cwd=cwd)

    def label(self, cwd: Path, name: str) -> None:
        """Make sure the newest commit names its patch."""
        body = self.git("log", "-1", "--format=%B", cwd=cwd)
        if f"{TRAILER}: " not in body:
            self.git("commit", "-q", "--amend", "--allow-empty", "--trailer", f"{TRAILER}: {name}", "-m", body, cwd=cwd)

    def fold(self, cwd: Path, base: str, name: str, known: set[str]) -> None:
        """Put uncommitted repairs into the patch they belong to; keep them on top if that conflicts."""
        self.add(cwd, known)
        if not self.staged(cwd):
            return
        owner = [c for n, c in self.stack(base, self.sha("HEAD", cwd)) if n == name][-1:]
        if owner:
            self.git("commit", "-q", f"--fixup={owner[0]}", cwd=cwd)
            keep = self.sha("HEAD", cwd)
            tree = self.git("rev-parse", "HEAD^{tree}", cwd=cwd)
            r = self.try_git("-c", "sequence.editor=true", "rebase", "-q", "-i", "--autosquash",
                             "--empty=keep", base, cwd=cwd)
            if r.ok and self.git("rev-parse", "HEAD^{tree}", cwd=cwd) == tree:
                return
            self.try_git("rebase", "--abort", cwd=cwd)
            self.git("reset", "-q", "--hard", keep, cwd=cwd)
            self.git("commit", "-q", "--amend", "-m", f"{name}: follow upstream",
                     "--trailer", f"{TRAILER}: {name}", cwd=cwd)
        else:
            self.git("commit", "-q", "-m", f"{name}: follow upstream", "--trailer", f"{TRAILER}: {name}", cwd=cwd)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48] or "patch"
