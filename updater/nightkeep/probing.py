"""Looking for promises that tonight's upstream breaks although everything merges and every test passes.

Typical case: upstream adds a second way to do something, and the patch guards only the first. No test knows the new way.
So a model gets the patch and the upstream changes near it, and may answer with a test. Its opinion counts for nothing;
the test counts if it behaves as judge() demands. This file chooses what to ask about and judges the answers.
"""
from __future__ import annotations

import re
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .repo import Repo
from .resolver import KNOWN, NEW
from .verify import SOURCES, Checks, Tree

SHOW = 45_000           # characters of upstream changes for one patch
NEAR = 0.5              # what a change has to share with the patch: one name of its own, or the same file
COMMON = 60             # a word in more files than this says nothing
WORD = re.compile(r"[A-Za-z_]\w{4,}")


@dataclass
class Near:
    patch: str
    score: float
    changes: str        # the nearest upstream changes, nearest first
    files: list[str]


def hunks(repo: Repo, checks: Checks, old: str, new: str) -> list[tuple[str, str]]:
    """[(file, changed piece)] of what upstream changed, without tests and documents."""
    out, name = [], ""
    for part in re.split(r"^(?=diff --git |@@ )", repo.git("diff", "-M", old, new, "--", *SOURCES), flags=re.M):
        if part.startswith("diff --git "):
            m = re.search(r"^\+\+\+ b/(.+)$", part, re.M)
            name = m.group(1) if m else ""
        elif part and name and not checks.is_test(name) and re.search(r"^\+", part, re.M):
            out.append((name, part))
    return out


def nearest(repo: Repo, checks: Checks, tree: Tree, stack: list[tuple[str, str]], old: str, new: str) -> list[Near]:
    """The patches that upstream came near to, nearest first. Near means: the same rare words, in the lines upstream adds
    and in the patch. Names of functions, settings, tables and files are such words, so callers, new entrances and
    code that works on the same data are found without knowing the language."""
    def words(diff: str, start: str) -> set[str]:
        return set(WORD.findall("\n".join(ln.split("@@")[-1] for ln in diff.splitlines()
                                          if ln.startswith(tuple(start)) and not ln.startswith(("+++", "---")))))

    pieces = [(f, p, words(p, "+")) for f, p in hunks(repo, checks, old, new)]
    mine: dict[str, Counter] = {}
    files: dict[str, set[str]] = {}
    for name, commit in stack:
        code = [f for f in repo.patch_files(commit) if not checks.is_test(f) and any(Path(f).match(s) for s in SOURCES)]
        diff = repo.git("diff", f"{commit}^", commit, "--", *code) if code else ""
        files.setdefault(name, set()).update(code)
        # what the patch changes, and the functions it does that in; its surroundings count half
        mine[name] = mine.get(name, Counter()) | Counter(words(diff, "+-@")) + Counter(words(diff, "+-@ "))
    every, spread = set().union(*mine.values()), Counter()
    if pieces and every:
        for f in repo.git("ls-files", "--", *SOURCES, cwd=tree.path).splitlines():
            if not checks.is_test(f) and (tree.path / f).is_file():
                spread.update(every & set(WORD.findall((tree.path / f).read_text(errors="replace"))))
    worth = {w: spread[w] ** -0.5 / 2 for w in every if 0 < spread[w] <= COMMON}
    found = []
    for name, own in mine.items():
        ranked = sorted(((sum(own[w] * worth[w] for w in own.keys() & said & worth.keys()) + (f in files[name]), f, p)
                         for f, p, said in pieces), key=lambda x: -x[0])
        ranked = [x for x in ranked if x[0] >= NEAR]
        text, seen = "", []
        for _, f, p in ranked:
            if len(text) < SHOW:
                text += f"--- {f}\n{p[:SHOW // 3]}\n"
                seen.append(f)
        if seen:
            found.append(Near(name, ranked[0][0], text, list(dict.fromkeys(seen))))
    return sorted(found, key=lambda n: -n.score)


def file_name(folder: Path, night: str) -> str:
    """Named like the tests that are there: test_x.py -> test_probing_<night>_<patch>.py, x.test.mjs -> probing_<...>.test.mjs.
    The patch is in it because pytest by default refuses two files of one name."""
    label = re.sub(r"[^0-9A-Za-z]", "_", f"{night}_{folder.name}")
    have = sorted(p.name for p in folder.glob("*.*") if "test" in p.name) if folder.is_dir() else []
    return re.sub(r"^(test_)?[^.]+", lambda m: f"{m[1] or ''}probing_{label}", (have or ["test_x.py"])[0])


def run_in(checks: Checks, tree: Tree, duty: Path, patch: str, file: str, text: bytes) -> tuple[set[str], str]:
    """(failed tests, output) of one proposed test in one version, next to that patch's duty tests."""
    here = tree.path / ".nk" / "probing"
    shutil.rmtree(here, ignore_errors=True)
    try:
        if duty.is_dir():
            shutil.copytree(duty, here)
        (here / patch).mkdir(parents=True, exist_ok=True)
        (here / patch / file).write_bytes(text)
        r = checks.command(checks.cfg.duty_test, tree, timeout=180, NK_TESTS=f".nk/probing/{patch}/{file}")
        failed = {k.split("::")[-1] for k in re.findall(checks.cfg.failed_line, r.out, re.M)}
        return failed if r.ok or failed else {"everything"}, r.out
    finally:
        shutil.rmtree(here, ignore_errors=True)


def judge(checks: Checks, old: Tree, new: Tree, pure: Tree, patch: str, file: str, text: bytes) -> tuple[str, str]:
    """(why this test proves nothing, or "", output of its failure). The file holds a test of the promise on the way that
    exists today, and one of the same promise on tonight's new way, which passes where that way does not exist."""
    names = checks.test_names(text.decode("utf-8", "replace"))
    if not any(KNOWN in n for n in names) or not any(NEW in n for n in names):
        return f"it does not have both a {KNOWN} and a {NEW} test", ""
    out = ""
    for _ in range(2):
        failed, out = run_in(checks, old, old.path / ".nk" / "duty", patch, file, text)
        if failed:
            return "it does not pass on the version running today", out
    for _ in range(2):
        failed, out = run_in(checks, new, new.path / ".nk" / "duty", patch, file, text)
        if not failed:
            return "it passes on tonight's version", ""
        if not all(NEW in n for n in failed):   # a renamed interface or a broken set-up fails here too
            return "the promise cannot be shown on the known way either", out
        if not re.search(checks.cfg.assert_line, out, re.M):
            return "it fails with an error, not with an assertion", out
    alone, _ = run_in(checks, pure, new.path / ".nk" / "duty", patch, file, text)
    if not any(KNOWN in n or n == "everything" for n in alone) and any(NEW in n for n in alone):
        return "upstream does the same without the patch, and the known way does not need the patch", out
    return "", out
