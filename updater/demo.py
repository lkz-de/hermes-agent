#!/usr/bin/env python3
"""Seven nights in about a minute, on a small web service with two patches. No model, no accounts, no network.

    python3 updater/demo.py            all nights
    python3 updater/demo.py --json     the same as JSON
    python3 updater/demo.py --keep     leave the folder for a look around

Needs Python 3.11+, git and pytest (`pip install pytest`).
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
from toy import Toy  # noqa: E402

FIX = """import sys; sys.stdin.read()
s = open('greet.py').read()
open('greet.py', 'w').write(s.replace('def finish(text):\\n    return text\\n', 'def finish(text):\\n    return text.upper()\\n'))
print('SUMMARY: upstream now uses finish(); moved the change there')
"""
MOVE = '''PREFIX = "hello"


def decorate(text):
    return text


def greeting(name):
    return finish(PREFIX + " " + name)


def finish(text):
    return text
'''
HOOK = "# MIGRATE"
SLOW = 'import time; time.sleep(2)\ntry: db.execute("alter table notes add column tag text")\nexcept sqlite3.OperationalError: pass\n'
LIVE = ('if data.endswith("/data"):\n    db.execute("insert into notes (body) values (\'written after the switch\')")\n'
        '    db.execute("delete from notes where id < 20"); db.commit()\n')


def story(t):
    app = t.up / "app.py"

    def bad(title, code):
        def go():
            t.commit("useful work", {"notes.txt": title})
            t.edit(title, "app.py", HOOK, code + HOOK)
        go.undo = lambda: t.commit("upstream repairs it", {"app.py": app.read_text().replace(code, "")})
        return go
    yield "Ordinary updates", lambda: t.commit("docs", {"README": "x"})
    yield "Upstream does not start (import error)", bad("import error", "import nosuchmodule\n")
    yield "Upstream hangs at start", bad("hang at start", "import time; time.sleep(600)\n")
    yield "A migration deletes old rows", bad("lossy migration", 'db.execute("delete from notes where id < 20"); db.commit()\n')
    yield "Slow start and a new column, but harmless", bad("add column", SLOW)
    yield "Upstream stops calling the function you patched; git sees no conflict", lambda: t.commit("move", {"greet.py": MOVE})
    yield "Damage that shows only after the switch, on live data", bad("breaks live", LIVE)


def main():
    root = Path(tempfile.mkdtemp(prefix="nightkeep-demo-"))
    (root / "resolver.py").write_text(FIX)
    t = Toy(root, f"{sys.executable} {root}/resolver.py")
    out = []
    try:
        for i, (title, change) in enumerate(story(t), 1):
            change()
            r = t.night(f"night-{i}")
            old = sum(x.startswith("old") for x in t.rows())
            rec = {"night": i, "upstream": title, "outcome": r["outcome"], "seconds": r["seconds"], "patches": r["patches"],
                   "reason": r["reason"], "answer": t.ask(), "old_rows": old, "events": r["events"]}
            out.append(rec)
            if "--json" not in sys.argv:
                print(f"\nNight {i}: {title}\n  outcome   {r['outcome']}  ({r['seconds']} s)"
                      + (f"\n  because   {r['reason'][:150]}" if r["reason"] else "")
                      + "\n  patches   " + ", ".join(f"{k} {v}" for k, v in r["patches"].items())
                      + f"\n  service   answers '{t.ask()}', {old} of 50 old rows present")
            getattr(change, "undo", lambda: None)()
    finally:
        t.close()
        if "--keep" in sys.argv:
            print("\nfolder:", root)
        else:
            shutil.rmtree(root, ignore_errors=True)
    if "--json" in sys.argv:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
