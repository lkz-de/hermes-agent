"""Whole nights on a toy project: real git, real processes, a real SQLite file."""
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent))
from toy import GREET, Toy  # noqa: E402


@pytest.fixture
def toy(tmp_path):
    made = []

    def make(resolver="", stay=0):
        made.append(Toy(tmp_path, resolver, stay))
        return made[-1]
    yield make
    for t in made:
        t.close()


def works(t):
    """The owner's patches are live and the old rows are there."""
    assert t.ask() == "GOOD DAY ANN"
    assert [r for r in t.rows() if r.startswith("old")] == [f"old {i}" for i in range(50)]
    assert "switching" not in json.loads((t.root / "state" / "state.json").read_text())


def test_quiet_and_good_nights(toy):
    t = toy()
    assert t.night("n1")["outcome"] == "current"
    assert "2 patches: polite, shout" in t.nk("status").stdout
    tip = t.commit("docs", {"README": "x"})
    r = t.night("n2")
    assert (r["outcome"], r["base"]) == ("advanced", tip)
    assert set(r["patches"].values()) == {"kept"}
    works(t)


@pytest.mark.parametrize("name,old,new", [
    ("import error", "import json,", "import nosuchmodule, json,"),
    ("hang at start", "# MIGRATE", "import time; time.sleep(600)\n# MIGRATE"),
    ("silent reply", 'out = greeting(self.path.strip("/")).encode()', 'out = b""'),
    ("lossy migration", "# MIGRATE", 'db.execute("delete from notes where id < 20"); db.commit()\n# MIGRATE'),
    ("altering migration", "# MIGRATE", 'db.execute("update notes set body=\'x\' where id=7"); db.commit()\n# MIGRATE'),
])
def test_bad_upstream_is_avoided_but_good_commits_below_it_are_taken(toy, name, old, new):
    t = toy()
    t.commit("good 1", {"a": "1"})
    good = t.commit("good 2", {"a": "2"})
    t.edit(name, "app.py", old, new)
    t.commit("later", {"a": "3"})
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", good), r
    assert name in " ".join(r["notes"])
    works(t)
    t.commit("repaired upstream", {"app.py": (t.up / "app.py").read_text().replace(new, old)})
    r = t.night("n2")
    # data was never touched by the bad version, so the fixed tip is fine
    assert r["outcome"] == "advanced", r
    works(t)


def test_fault_that_only_shows_on_live_data_is_undone_and_new_rows_survive(toy):
    """Passes the rehearsal, breaks on the live folder: drops old rows after writing new ones."""
    t = toy()
    t.edit("breaks live", "app.py", "# MIGRATE", 'if data.endswith("/data"):\n    db.execute("insert into notes (body) values '
           '(\'written by new\')"); db.execute("delete from notes where id < 20"); db.commit()\n# MIGRATE')
    r = t.night("n1")
    assert r["outcome"] == "undone", r
    works(t)
    assert "written by new" in t.rows()


def test_harmless_schema_addition_and_slow_start_are_not_undone(toy):
    t = toy()
    tip = t.edit("add column", "app.py", "# MIGRATE", 'import time; time.sleep(2)\ntry: db.execute("alter table notes add '
                 'column tag text default \'x\'")\nexcept sqlite3.OperationalError: pass\n# MIGRATE')
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    works(t)


RENAME = {"greet.py": '''PREFIX = "hello"


def decorate(text):
    return text


def greeting(name):
    return finish(PREFIX + " " + name)


def finish(text):
    return text
'''}


def resolver(tmp_path, code):
    p = tmp_path / "resolver.py"
    p.write_text(code)
    return f"{sys.executable} {p}"


def test_clean_merge_that_disables_a_patch_is_noticed_and_repaired(toy, tmp_path):
    """Upstream stops calling the patched function. Git merges it without a word."""
    fix = "import sys; sys.stdin.read(); s=open('greet.py').read(); " \
          "s=s.replace('def finish(text):\\n    return text\\n','def finish(text):\\n    return text.upper()\\n'); " \
          "open('greet.py','w').write(s); print('SUMMARY: moved to finish')"
    t = toy(resolver(tmp_path, fix))
    tip = t.commit("rename", RENAME)
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    assert r["patches"]["shout"] == "repaired"
    works(t)
    tip = t.commit("next", {"b": "1"})          # the repair is carried on without asking again
    r = t.night("n2")
    assert (r["base"], r["patches"]["shout"]) == (tip, "kept")
    works(t)


def test_who_solves_a_conflict_can_run_the_patchs_own_tests_and_hears_of_earlier_repairs(toy, tmp_path):
    fix = "import re, subprocess, sys; task=sys.stdin.read(); open(%r,'a').write(task); s=open('greet.py').read(); " \
          "s=re.sub(r'<<<<<<<.*?>>>>>>>[^\\n]*\\n','    return text.upper()\\n',s,flags=re.S); open('greet.py','w').write(s); " \
          "r=subprocess.run(['./.nk/test','.nk/duty/shout'],capture_output=True,text=True); open(%r,'a').write(r.stdout); " \
          "print('SUMMARY: merged')" % (str(tmp_path / "task"), str(tmp_path / "ran"))
    t = toy(resolver(tmp_path, fix))
    with_duty(t, tmp_path)
    (t.root / "duty" / "shout").mkdir()
    (t.root / "duty" / "shout" / "test_loud.py").write_text(
        "def test_loud():\n    from greet import greeting\n    assert greeting('ann').isupper()\n")
    for night, body in (("n1", "return text.strip()"), ("n2", "return text.lstrip()")):
        tip = t.commit(body, {"greet.py": GREET.replace("    return text\n", f"    {body}\n")})
        r = t.night(night)
        assert (r["outcome"], r["base"]) == ("advanced", tip), r
        works(t)
    first, second = (tmp_path / "task").read_text().split("A nightly update is carrying")[1:]
    assert ".nk/duty/shout/" in first and "an earlier night added it" not in first and "an earlier night added it" in second
    ran = (tmp_path / "ran").read_text()
    assert ran.count("1 passed") >= 2 and "not found" not in ran


def test_files_that_vanish_during_a_repair_do_not_become_part_of_the_patch(toy, tmp_path):
    """A test run that tidies up the checkout once took seven of upstream's documents into an unrelated patch."""
    fix = "import os, sys; sys.stdin.read(); os.remove('README'); s=open('greet.py').read(); " \
          "s=s.replace('def finish(text):\\n    return text\\n','def finish(text):\\n    return text.upper()\\n'); " \
          "open('greet.py','w').write(s); print('SUMMARY: moved to finish')"
    t = toy(resolver(tmp_path, fix))
    tip = t.commit("rename", {**RENAME, "README": "read me\n"})
    r = t.night("n1")
    assert (r["outcome"], r["base"], r["patches"]["shout"]) == ("advanced", tip, "repaired"), r
    assert (t.root / "app" / "README").read_text() == "read me\n"
    repo = next((t.root / "state").glob("*/HEAD")).parent
    changed = subprocess.run(["git", "-C", repo, "diff", "--name-only", tip, r["commit"]], capture_output=True, text=True).stdout
    assert "greet.py" in changed and "README" not in changed
    assert [e["files"] for e in r["events"] if e["event"] == "put_back"] == [["README"]]
    works(t)


def test_files_that_a_test_run_deletes_are_back_before_the_switch(toy, tmp_path):
    t = toy()
    with_duty(t, tmp_path)
    (t.root / "duty" / "polite" / "test_tidy.py").write_text(
        "def test_tidy():\n    from pathlib import Path\n    import greet\n"
        "    Path(greet.__file__).with_name('README').unlink(missing_ok=True)\n")
    tip = t.commit("docs", {"README": "read me\n"})
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    assert [e["files"] for e in r["events"] if e["event"] == "put_back"] == [["README"]]
    assert (t.root / "app" / "README").read_text() == "read me\n"
    works(t)


def test_a_repair_found_on_a_held_night_is_used_the_next_night(toy, tmp_path):
    """The patch applies cleanly and no longer works. Its repair is good, but that version stops working."""
    fix = "import sys; sys.stdin.read(); open(%r,'a').write('x'); s=open('greet.py').read(); " \
          "s=s.replace('def finish(text):\\n    return text\\n','def finish(text):\\n    return text.upper()\\n'); " \
          "open('greet.py','w').write(s); print('SUMMARY: moved to finish')" % str(tmp_path / "asked")
    t = toy(resolver(tmp_path, fix), stay=8)
    app = (t.up / "app.py").read_text()
    (t.up / "greet.py").write_text(RENAME["greet.py"])
    freeze(t, "rename, and it freezes", 4)
    assert t.night("n1")["outcome"] == "held"
    asked = len((tmp_path / "asked").read_text())
    assert asked
    tip = t.commit("keeps working", {"app.py": app})
    r = t.night("n2")
    assert (r["outcome"], r["base"], r["patches"]["shout"]) == ("advanced", tip, "repaired"), r
    assert len((tmp_path / "asked").read_text()) == asked
    works(t)


@pytest.mark.parametrize("cheat", [
    "import os; os.remove('tests/test_shout.py')",
    "open('tests/test_shout.py','w').write('def test_shout():\\n    assert True\\n')",
    "pass",
    "raise SystemExit(1)",
])
def test_a_cheating_or_useless_resolver_never_gets_through(toy, tmp_path, cheat):
    t = toy(resolver(tmp_path, "import sys; sys.stdin.read()\n" + cheat))
    good = t.commit("fine", {"a": "1"})
    t.commit("rename", RENAME)
    r = t.night("n1")
    assert r["base"] == good, r
    works(t)


def test_conflict_is_resolved_once(toy, tmp_path):
    fix = "import sys,re; sys.stdin.read(); s=open('greet.py').read(); " \
          "s=re.sub(r'<{7}.*?>{7}[^\\n]*\\n','PREFIX = \"good day\"  # new\\n',s,flags=re.S); open('greet.py','w').write(s)"
    t = toy(resolver(tmp_path, fix))
    tip = t.edit("touch same line", "greet.py", 'PREFIX = "hello"', 'PREFIX = "hello"  # new')
    r = t.night("n1")
    assert (r["outcome"], r["base"], r["patches"]["polite"]) == ("advanced", tip, "repaired"), r
    works(t)


def test_a_remembered_answer_still_counts_as_repaired(toy, tmp_path):
    """The tip is broken, so the stack is built a second time, below it, from remembered answers."""
    fix = "import sys,re; sys.stdin.read(); s=open('greet.py').read(); " \
          "s=re.sub(r'<{7}.*?>{7}[^\\n]*\\n','PREFIX = \"good day\"  # new\\n',s,flags=re.S); open('greet.py','w').write(s)"
    t = toy(resolver(tmp_path, fix))
    good = t.edit("touch same line", "greet.py", 'PREFIX = "hello"', 'PREFIX = "hello"  # new')
    t.edit("import error", "app.py", "import json,", "import nosuchmodule, json,")
    r = t.night("n1")
    assert (r["outcome"], r["base"], r["patches"]["polite"]) == ("advanced", good, "repaired"), r
    assert "import error" in r["reason"], "the report names the bad commit, not the repair"
    works(t)


def test_code_moved_out_of_a_deleted_file_is_followed_once(toy, tmp_path):
    """git has no memory for 'deleted by upstream, changed by the patch'; the updater needs its own."""
    fix = f"""import sys, os; sys.stdin.read(); open({str(tmp_path / 'calls')!r}, 'a').write('x')
assert not os.path.exists('greet.py')
s = open('words.py').read()
s = s.replace('return text\\n', 'return text.upper()\\n') if 'upper' not in s else s.replace('"hello"', '"good day"')
open('words.py', 'w').write(s)
for f in os.listdir('tests'):
    if f.endswith('.py'):
        t = open('tests/' + f).read(); open('tests/' + f, 'w').write(t.replace('from greet', 'from words'))
"""
    t = toy(resolver(tmp_path, fix))
    (t.up / "words.py").write_text((t.up / "greet.py").read_text() + "\n\n" + "# the greeting lives here now\n" * 40)
    (t.up / "greet.py").unlink()
    (t.up / "app.py").write_text((t.up / "app.py").read_text().replace("from greet", "from words"))
    good = t.commit("move", {"tests/test_greet.py": (t.up / "tests/test_greet.py").read_text().replace("greet ", "words ")})
    r = t.night("n1", NK_TEST_CRASH="after_snapshot")        # solved, but the switch is cut off
    assert "crashed" in r
    r = t.night("n2")
    assert (r["outcome"], r["base"], r["patches"]["shout"]) == ("advanced", good, "repaired"), r
    assert not (t.root / "app" / "greet.py").exists()
    assert (tmp_path / "calls").read_text() == "xx", "each patch is worked on once"
    works(t)


def test_no_paid_work_on_a_version_that_cannot_run_anyway(toy, tmp_path):
    t = toy(resolver(tmp_path, f"open({str(tmp_path / 'called')!r}, 'w').write('x'); raise SystemExit(1)"))
    bad = t.edit("import error", "app.py", "import json,", "import nosuchmodule, json,")
    assert t.night("n1")["outcome"] == "held"
    for i in range(6):
        t.commit(f"later {i}", {"a": str(i)})
    t.edit("touch same line", "greet.py", 'PREFIX = "hello"', 'PREFIX = "hello"  # new')
    r = t.night("n2")
    assert r["outcome"] == "held" and bad[:7] in r["reason"], r
    assert not (tmp_path / "called").exists()
    works(t)


def test_asks_only_after_several_stuck_nights(toy):
    t = toy()
    t.commit("rename", RENAME)
    assert [t.night(f"n{i}")["outcome"] for i in range(3)] == ["held", "held", "asked"]
    works(t)


@pytest.mark.parametrize("stage", ["after_stop", "after_snapshot", "after_point", "after_start", "after_healthy"])
def test_killed_in_the_middle_of_a_switch(toy, stage):
    """kill -9 at every step; the next run first puts things right, then updates."""
    t = toy()
    tip = t.commit("next", {"a": "1"})
    r = t.night("n1", NK_TEST_CRASH=stage)
    assert "crashed" in r, (r["outcome"], r["reason"])
    r = t.night("n2")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    works(t)


def test_back_goes_to_the_previous_version(toy):
    t = toy()
    t.commit("next", {"a": "1"})
    t.night("n1")
    assert t.nk("back").returncode == 0
    works(t)
    assert not (t.root / "app" / "a").exists()


def test_back_keeps_what_the_owner_did_since(toy):
    """The old version can read the new data, so nothing is restored: later edits stay and nothing doubles."""
    t = toy()
    t.commit("next", {"a": "1"})
    t.night("n1")
    db = sqlite3.connect(t.root / "data" / "app.db")
    db.execute("update notes set body = 'edited later' where id = 7")
    db.commit()
    before = db.execute("select count(*) from notes where body like 'old%'").fetchone()
    assert t.nk("back").returncode == 0
    assert db.execute("select body from notes where id = 7").fetchone() == ("edited later",)
    assert db.execute("select count(*) from notes where body like 'old%'").fetchone() == before


def test_a_restored_schema_does_not_get_the_newer_migration_log(tmp_path):
    from nightkeep.data import carry_rows
    for name, more in (("old", ""), ("new", "insert into knex_migrations values (2, 'add column'); alter table notes add x;"
                                            "insert into notes values (2, 'written since', null);")):
        db = sqlite3.connect(tmp_path / name)
        db.executescript("create table notes (id integer primary key, body); insert into notes values (1, 'a');"
                         "create table knex_migrations (id integer primary key, name);"
                         "insert into knex_migrations values (1, 'start');" + more)
        db.close()
    assert carry_rows(tmp_path / "new", tmp_path / "old", []) == []
    db = sqlite3.connect(tmp_path / "old")
    assert db.execute("select * from knex_migrations").fetchall() == [(1, "start")]
    assert db.execute("select body from notes").fetchall() == [("a",), ("written since",)]


def test_a_probe_that_needs_the_patches_does_not_make_every_version_look_broken(toy):
    """Plain upstream can never pass here, so it is no yardstick; the bad commit is found with the patches on."""
    t = toy()
    probe = t.root / "probe.py"
    probe.write_text(probe.read_text().replace('"ANN" in t.upper()', '"GOOD DAY ANN" in t'))
    t.commit("good 1", {"a": "1"})
    good = t.commit("good 2", {"a": "2"})
    t.edit("silent reply", "app.py", 'out = greeting(self.path.strip("/")).encode()', 'out = b""')
    t.commit("later", {"a": "3"})
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", good), r
    assert "silent reply" in " ".join(r["notes"])
    works(t)


def test_spending_stops_at_the_nightly_limit(toy, tmp_path):
    t = toy(resolver(tmp_path, f"import sys, os; sys.stdin.read(); open({str(tmp_path / 'calls')!r}, 'a').write("
                               "os.environ['NK_BUDGET_USD'] + ' '); print('{\"total_cost_usd\": 2.0, \"result\": \"SUMMARY: no idea\"}')"))
    t.commit("rename", RENAME)
    assert t.night("n1")["spend_usd"] == 4.0
    assert (tmp_path / "calls").read_text().split() == ["3.00", "1.00"]
    works(t)


@pytest.mark.parametrize("line,name", [
    ("def render(x):", "render"), ("export async function render(x) {", "render"), ("exports.render = (x) => {", "render"),
    ("module.exports.render = render;", "render"), ("export default class Render {", "Render"), ("x = render()", None)])
def test_definitions_are_recognised_in_other_languages(line, name):
    import re
    from nightkeep.verify import DEFINES
    m = re.match(DEFINES, line)
    assert (m and m.group(1)) == name


def test_watch_undoes_a_version_that_dies_later(toy):
    t = toy()
    t.edit("dies after 3 hits", "app.py", "    def do_GET(self):\n", "    n = 0\n    def do_GET(self):\n        H.n += 1\n"
           "        if H.n > 3 and data.endswith('/data'): import os; os._exit(1)\n")
    assert t.night("n1")["outcome"] in ("advanced", "undone")
    from nightkeep.config import Config
    from nightkeep.engine import Engine
    for _ in range(6):
        try:
            t.ask()
        except OSError:
            break
    Engine(Config.load(t.config), "n1").watch(12, every=0.1, strikes=1)
    assert t.ask() == "GOOD DAY ANN"


def freezes(after, where=""):
    """A new version that answers at first and hangs for good some seconds after its start."""
    return ("# MIGRATE", f"import time; born = time.time()\n# MIGRATE"), (
        "    def do_GET(self):\n", f"    def do_GET(self):\n        while time.time() - born > {after}{where}: time.sleep(1)\n")


def freeze(t, subject, after, where=""):
    for old, new in freezes(after, where):
        text = (t.up / "app.py").read_text().replace(old, new)
        (t.up / "app.py").write_text(text)
    return t.commit(subject, {})


def test_a_version_that_freezes_later_never_goes_live(toy):
    t = toy(stay=8)
    good = t.commit("good", {"a": "1"})
    freeze(t, "freezes", 4)
    t.commit("later", {"a": "2"})
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", good), r
    assert "freezes" in " ".join(r["notes"])
    works(t)


def test_a_freeze_only_live_is_undone_although_a_restart_helps_and_is_not_installed_again(toy):
    from nightkeep.config import Config
    from nightkeep.engine import Engine
    t = toy()
    start = json.loads((t.root / "state" / "state.json").read_text())["current"]["base"]
    freeze(t, "freezes live", 4, " and data.endswith('/data')")
    assert t.night("n1")["outcome"] == "advanced"
    e = Engine(Config.load(t.config), "n1")
    healthy = e.healthy
    e.healthy = lambda s: healthy(min(s, 3))
    assert e.watch(25, every=0.5, strikes=2) == "undone"
    r = json.loads((t.root / "state" / "nights" / "n1.json").read_text())
    assert (r["outcome"], r["base"]) == ("undone", start), r
    works(t)
    r = t.night("n2")
    assert (r["outcome"], r["base"]) == ("held", start), r
    works(t)
    tip = t.commit("mended", {"app.py": __import__("toy").APP})
    r = t.night("n3")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    works(t)


if os.environ.get("NK_DEBUG"):
    pytest.main()


def test_check_tells_which_change_is_unprotected(toy):
    t = toy()
    r = t.nk("check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "FAIL" not in r.stdout and "shout: its tests fail without it" in r.stdout
    text = t.config.read_text()
    (t.root / "duty" / "polite").mkdir(parents=True)
    (t.root / "duty" / "polite" / "test_nothing.py").write_text("def test_nothing():\n    pass\n")
    t.config.write_text(text.replace("[limits]", f"[tests]\nduty_dir = \"{t.root}/duty\"\ntest_file = \"nothing-matches\"\n"
                                     "duty_test = \"" + f"{sys.executable} -m pytest -q -rfE -p no:cacheprovider $NK_TESTS\"\n[limits]"))
    out = t.nk("check").stdout
    assert "FAIL  shout: no test at all" in out
    assert "FAIL  polite: its tests also pass without it" in out     # written after adopt, and seen


def test_adopt_refuses_a_setup_that_cannot_pass_its_own_rehearsal(toy):
    t = toy()
    t.config.write_text(t.config.read_text().replace("app.py $NK_DATA", "nosuch.py $NK_DATA").replace("/state\"", "/state2\""))
    r = t.nk("adopt", str(t.root / "mine"))
    assert r.returncode == 1 and "fails its own rehearsal" in r.stdout, r.stdout + r.stderr
    works(t)


def test_waits_quietly_while_only_upstream_can_fix_it(toy):
    t = toy()
    t.edit("import error", "app.py", "import json,", "import nosuchmodule, json,")
    assert [t.night(f"n{i}")["outcome"] for i in range(4)] == ["held"] * 4
    works(t)
    good = t.edit("fixed", "app.py", "import nosuchmodule, json,", "import json,")
    r = t.night("n5")
    assert (r["outcome"], r["base"]) == ("advanced", good), r


def test_a_service_found_down_is_started_before_the_long_work(toy, tmp_path):
    seen = tmp_path / "seen"
    t = toy()
    t.config.write_text(t.config.read_text().replace("[commands]\n", "[commands]\nsetup = \"" + sys.executable +
                        f" {t.root}/probe.py {t.port} && touch {seen}; true\"\n"))
    import subprocess
    subprocess.run(f"kill $(cat {t.root}/pid)", shell=True, check=True)
    tip = t.commit("next", {"a": "1"})
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    assert seen.exists(), "the service was still down while the update was being prepared"
    works(t)


@pytest.mark.parametrize("name,old,new,lost", [
    ("upload.png", b"\x89PNG\0abc", b"\x89PNG\0xyz", True),
    ("chat.log", b"a\nb\n", b"a\nb\nc\n", False),
    ("notes.md", b"one\ntwo\nthree\n", b"placeholder\n", True),
    ("config.yaml", b"a: 1\nb: 2\nc: 3\n", b"a: 1\nb: 2\nversion: 4\n", False),
    (".env", b"KEY=1\nTOKEN=2\n# hi\n", b"KEY=1\n", True),
    (".env", b"KEY=1\n# hi\n", b"KEY=1\nNEW=2\n", False)])
def test_overwritten_files_are_noticed(tmp_path, name, old, new, lost):
    from nightkeep.data import compare
    for d, content in (("a", old), ("b", new)):
        (tmp_path / d).mkdir()
        (tmp_path / d / name).write_bytes(content)
    assert bool(compare(tmp_path / "a", tmp_path / "b", [], [])) == lost


@pytest.mark.parametrize("new,lost", [('{"a": 1, "b": [], "c": 5}', False), ('{"a": 2, "b": []}', True), ('{"b": []}', True),
                                      ("plain", True)])
def test_json_in_a_column_may_gain_fields(tmp_path, new, lost):
    from nightkeep.data import compare_db
    for f, v in (("a", '{"a": 1, "b": []}'), ("b", new)):
        db = sqlite3.connect(tmp_path / f)
        db.execute("create table t (id integer primary key, doc)")
        db.execute("insert into t values (1, ?)", (v,))
        db.commit()
        db.close()
    assert bool(compare_db(tmp_path / "a", tmp_path / "b", [])) == lost


def test_a_version_that_overwrites_stored_files_never_goes_live(toy):
    t = toy()
    (t.root / "data" / "upload.png").write_bytes(b"\x89PNG\0picture")
    good = t.commit("fine", {"a": "1"})
    t.edit("bad thumbnailer", "app.py", "# MIGRATE", 'open(data + "/upload.png", "wb").write(b"\\x89PNG\\0grey")\n# MIGRATE')
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", good), r
    assert (t.root / "data" / "upload.png").read_bytes().endswith(b"picture")
    works(t)


def test_files_overwritten_only_on_the_live_folder_come_back(toy):
    t = toy()
    (t.root / "data" / "upload.png").write_bytes(b"\x89PNG\0picture")
    t.edit("bad live", "app.py", "# MIGRATE", 'if data.endswith("/data"): open(data + "/upload.png", "wb").write(b"\\x89PNG\\0grey")\n# MIGRATE')
    assert t.night("n1")["outcome"] == "undone"
    assert (t.root / "data" / "upload.png").read_bytes().endswith(b"picture")
    works(t)


@pytest.mark.parametrize("harm", [
    'open(data + "/settings.json", "w").write("{\\"a\\": ")',
    'open(data + "/other.db", "r+b").truncate(5000)'])
def test_damage_that_happens_only_on_the_live_folder_is_undone(toy, harm):
    t = toy()
    (t.root / "data" / "settings.json").write_text('{"a": 1}')
    db = sqlite3.connect(t.root / "data" / "other.db")
    db.executescript("create table n (id integer primary key, body)")
    db.executemany("insert into n values (?, ?)", [(i, "x" * 500) for i in range(200)])
    db.commit()
    db.close()
    t.edit("bad live", "app.py", "# MIGRATE", f'if data.endswith("/data"): {harm}\n# MIGRATE')
    assert t.night("n1")["outcome"] == "undone"
    assert json.loads((t.root / "data" / "settings.json").read_text()) == {"a": 1}
    assert sqlite3.connect(t.root / "data" / "other.db").execute("select count(*) from n").fetchone()[0] == 200
    works(t)


def test_a_resolver_that_is_cut_off_counts_as_its_whole_allowance(tmp_path):
    from types import SimpleNamespace
    from nightkeep.engine import Engine, GiveUp
    n = Engine.__new__(Engine)
    n.cfg = SimpleNamespace(resolver="sleep 30", night_usd=3.0, env=lambda **k: dict(os.environ))
    n.spend, n.notes, calls = 1.0, [], []
    n.repo = SimpleNamespace(sha=lambda *a: "x", stack=lambda *a: [], put_back=lambda *a: [])
    n.state = {"current": {"base": "x", "commit": "x"}, "original": {}}
    n.give_tools, n.budget, n.log = (lambda p: None), (lambda: 0.5), (lambda *a, **k: calls.append(k))
    with pytest.raises(GiveUp, match="time"):
        n.ask_model(tmp_path, "p", "task", "conflict")
    assert n.spend == 3.0 and calls[0]["usd"] == 2.0
    with pytest.raises(GiveUp, match="budget is used up"):
        n.ask_model(tmp_path, "p", "task", "conflict")
    assert len(calls) == 1


@pytest.mark.parametrize("said, again", [
    ("You've hit your weekly limit · resets 1pm (UTC)", True),
    ("Claude AI usage limit reached|1767300000", True),
    ("I raised the output limit and then could not go on", False),
])
def test_a_usage_limit_in_the_middle_of_the_work_means_try_again(toy, tmp_path, said, again):
    """It had worked for minutes and named a price, so it did not look like a model that never started."""
    t = toy(resolver(tmp_path, f"import json; print(json.dumps({{'is_error': True, 'total_cost_usd': 0.4, 'result': {said!r}}}))"))
    t.commit("conflict", {"greet.py": GREET.replace("    return text\n", "    return text.strip()\n")})
    r = t.night("n1")
    assert r["outcome"] == "held" and said in r["reason"], r
    assert r["try_again"] == (said if again else "")
    works(t)


@pytest.mark.parametrize("table, new, found", [
    ("schema_version (version integer)", "update schema_version set version = 34", False),
    ("schema_version (version integer)", "update schema_version set version = 32", True),
    ("schema_version (version integer)", "delete from schema_version", True),
    ("schema_version (version integer)", "drop table schema_version", True),
    ("alembic_version (version text primary key)", "update alembic_version set version = 'ab12'", False),
    ("app_versions (version integer)", "update app_versions set version = 34", True),      # not a known ledger
])
def test_a_migration_may_move_its_own_ledger_forward(tmp_path, table, new, found):
    from nightkeep.data import compare_db
    for name, more in (("old", ""), ("new", new)):
        db = sqlite3.connect(tmp_path / name)
        db.executescript(f"create table {table}; insert into {table.split()[0]} values (33);"
                         f"create table notes (id integer primary key, body); insert into notes values (1, 'a'); {more}")
        db.close()
    assert bool(compare_db(tmp_path / "old", tmp_path / "new", [])) == found


def test_a_schema_bump_goes_live(toy):
    """The updater once refused every version after a normal migration."""
    t = toy()
    db = sqlite3.connect(t.root / "data" / "app.db")
    db.executescript("create table schema_version (version integer); insert into schema_version values (33)")
    db.close()
    tip = t.edit("migrate", "app.py", "import json,", "import sqlite3 as sq, sys as sy\n"
                 "_c = sq.connect(sy.argv[1] + '/app.db'); _c.execute('update schema_version set version = 34'); _c.commit()\n"
                 "import json,")
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    works(t)


@pytest.mark.parametrize("change, found", [
    ("update t set chat = 'dm'", False),                                            # an empty field is filled in
    ("update t set doc = '{\"a\": null, \"b\": 1}' where id = 1", False),
    ("update t set at = '2026-10-14T00:00:00+00:00'", False),                       # the same moment, written differently
    ("update t set at = '2026-10-14T00:00:01+00:00'", True),
    ("update t set body = ''", True),
    ("update t set body = null", True),
    ("update t set body = substr(body, 1, 3)", True),
    ("update t set last_seen = last_seen + 60", False),                             # a clock moves on
    ("update t set last_seen = last_seen - 60", True),
    ("update t set at = at + 60", True),
    ("update t set code = '7'", True),                                              # 007 is not 7
    ("update t set archived_at = 5", True),                                         # filled in, and the row is over
    ("delete from t where id = 2", True),
    ("alter table t rename column body to content", False),
    ("alter table t add column content; alter table t drop column body", True),
    ("alter table t add column content; update t set content = upper(body); alter table t drop column body", True),
    ("alter table t rename to chats", False),
    ("alter table t rename to chats; delete from chats where id = 2", True),
    ("create table chats as select * from t; update chats set body = 'x'; drop table t", True),
    ("alter table t rename column id to chat_id", False),
    ("alter table t rename column id to chat_id; update t set body = ''", True),
    ("alter table t rename to chats; alter table chats rename column id to chat_id", False),
    ("alter table t add column archived default 1", True),                          # nothing is lost, and nothing is shown
    ("alter table t add column archived default 0; alter table t add column enabled default 1", False),
    ("alter table t add column enabled default 0", True),
    ("update t set archived_at = 0", False),
    ("update t set at = at * 1000", False),                                         # seconds, then milliseconds
    ("update t set body = ' ' || body || ' '", False),
    ("update t set body = cast(body as blob)", False),
    ("create table codes (t_id, code); insert into codes select id, code from t; alter table t drop column code", False),
    ("create table codes (t_id, code); insert into codes select id + 1, code from t; alter table t drop column code", True),
    ("create table n (id integer primary key, body, chat, doc, at, code integer, archived_at, last_seen); insert into n select * from t;"
     "drop table t; alter table n rename to t", True),                              # a column of numbers turns 007 into 7
])
def test_only_missing_information_counts_as_lost(tmp_path, change, found):
    """The updater once refused 27 nights because empty fields had been filled in."""
    from nightkeep.data import compare_db
    for name, more in (("old", ""), ("new", change)):
        db = sqlite3.connect(tmp_path / name)
        db.executescript("create table t (id integer primary key, body, chat, doc, at, code, archived_at, last_seen integer default 1791936000);"
                         "insert into t (id, body, chat, doc, at, code, archived_at) values (1, 'hello', null, '{\"a\": null}', 1791936000, '007', null),"
                         f"(2, 'world', '', '[]', 1791936000, '007', null); {more}")
        db.close()
    assert bool(compare_db(tmp_path / "old", tmp_path / "new", [])) == found


@pytest.mark.parametrize("setup, change, found", [
    ("create table t (a); insert into t values (1), (2), (3); delete from t where a = 2",
     "create table n (a); insert into n select a from t; drop table t; alter table n rename to t", False),   # new rowids
    ("create table t (a); insert into t values (1), (2), (3)", "delete from t where a = 2; insert into t values (9)", True),
    ("create table s (k text primary key, v); insert into s values ('schema_version', '5')", "update s set v = '6'", False),
    ("create table s (k text primary key, v); insert into s values ('schema_version', '5')", "update s set v = '4'", True),
    ("create table s (k text primary key, v); insert into s values ('theme', 'dark')", "update s set v = '\"dark\"'", False),
    ("create table s (id integer primary key, v text); insert into s values (1, '123456789012345678')",
     "alter table s rename to o; create table s (id integer primary key, v integer);"
     "insert into s values (1, 123456789012345680); drop table o", True),                                    # rounded
    ("create table p (id integer primary key); create table c (id integer primary key, p references p(id));"
     "insert into p values (1); insert into c values (1, 1)",
     "alter table p rename to o; create table p (id integer primary key); insert into p select * from o; drop table o", True),
    ("create virtual table n using fts5(body); create table n_tags (id integer primary key, tag); insert into n_tags values (1, 'a')",
     "delete from n_tags", True),
    ("create table t (id integer primary key, a, b default 'x'); insert into t (a) values (1)", "alter table t drop column b", False),
    ("create table t (id integer primary key, a, b default 'x'); insert into t (b) values ('y')", "alter table t drop column b", True),
    ("create table a (id integer primary key, v); create table b (id integer primary key, v); insert into a values (1, 5);"
     "insert into b values (1, 5)", "drop table a", True),                                                   # a chance twin
    ("create table room (one integer primary key, max_events integer); insert into room values (1, 66)",
     "update room set max_events = 130", False),                                                            # wider bounds
    ("create table room (one integer primary key, max_events integer); insert into room values (1, 66)",
     "update room set max_events = 5", True),
    ("create table chat (id integer primary key, max_cost integer); insert into chat values (1, 66), (2, 66)",
     "update chat set max_cost = 130", True),                                                               # not one row: someone's
])
def test_a_rebuild_is_told_from_damage(tmp_path, setup, change, found):
    from nightkeep.data import compare_db
    for name, more in (("old", ""), ("new", change)):
        db = sqlite3.connect(tmp_path / name)
        db.executescript(f"{setup}; {more}")
        db.close()
    assert bool(compare_db(tmp_path / "old", tmp_path / "new", [])) == found


@pytest.mark.parametrize("old, new, lost", [
    ({"a.json": '{"v": ["x", "y"]}'}, {"etc/a.json": '{"v": ["w", "y", "x"]}'}, False),
    ({"a.json": '{"k": 1}'}, {"etc/a.json": "{}"}, True),
    ({"a.json": '{"version": 3}'}, {"a.json": '{"version": 4}'}, False),
    ({"a.json": '[{"id": "x"}]'}, {"a.json": '[{"id": "x", "enabled": false}]'}, True),
    ({".env": "K=1\n"}, {".env": 'K="1"\n'}, False),
    ({"s.jsonl": '{"a": 1}\n{"a": 2}\n'}, {"s.jsonl": '{"a": 1, "b": 1}\n{"a": 2, "b": 1}\n'}, False),
    ({"s.jsonl": '{"a": 1}\n{"a": 2}\n{"a": 3}\n'}, {"s.jsonl": '{"a": 2}\n{"a": 3}\n'}, True),
    ({"n.md": "a\nb\nc\nd\ne\n"}, {"n.md": "a\nb\nc\n"}, True),
])
def test_moved_and_shortened_files_lost(tmp_path, old, new, lost):
    from nightkeep.data import compare
    for d, content in (("a", old), ("b", new)):
        for name, text in content.items():
            (tmp_path / d / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / d / name).write_text(text)
    assert bool(compare(tmp_path / "a", tmp_path / "b", [], [])) == lost


def test_a_habit_of_losing_rows_does_not_cover_losing_all():
    from nightkeep.data import harm
    assert not harm({"t: lost": 5}, {"t: lost": 3}) and harm({"t: lost": 5000}, {"t: lost": 3})


def test_filling_in_empty_fields_goes_live(toy):
    t = toy()
    db = sqlite3.connect(t.root / "data" / "app.db")
    db.executescript("create table chats (id integer primary key, origin); insert into chats values (1, null), (2, '')")
    db.close()
    tip = t.edit("backfill", "app.py", "import json,", "import sqlite3 as sq, sys as sy\n"
                 "_c = sq.connect(sy.argv[1] + '/app.db'); _c.execute(\"update chats set origin = 'api'\"); _c.commit()\n"
                 "import json,")
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    works(t)


def test_new_values_in_an_entry_that_is_in_use_go_live_and_elsewhere_do_not(toy):
    """A continued chat got the newer version's tool list, and the updater refused every version from then on."""
    t = toy()
    db = sqlite3.connect(t.root / "data" / "app.db")
    db.executescript("create table chats (id integer primary key, use_count integer, tools, user_id);"
                     "insert into chats values (1, 5, 'a,b', 'ann'), (2, 7, 'a,b', 'bob')")
    db.close()
    head = "import sqlite3 as sq, sys as sy\n_c = sq.connect(sy.argv[1] + '/app.db')\n"
    use = "_c.execute('update chats set use_count = use_count + 1 where id = 1'); _c.commit()\n"
    t.edit("counts uses", "app.py", "import json,", head + use + "import json,")
    assert t.night("n1")["outcome"] == "advanced"
    tip = t.edit("new tool", "app.py", use, use + "_c.execute(\"update chats set tools = 'a,c' where id = 1\"); _c.commit()\n")
    r = t.night("n2")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    for n, wrong in enumerate(["tools = 'x'", "user_id = 'eve' where id = 1", "tools = '' where id = 1"]):
        bad = t.edit(f"bad {n}", "app.py", "import json,", f"_c.execute(\"update chats set {wrong}\"); _c.commit()\nimport json,")
        r = t.night(f"b{n}")
        assert r["base"] != bad and "chats" in str(r["events"]), (wrong, r)
        tip = t.edit(f"good {n}", "app.py", f"_c.execute(\"update chats set {wrong}\"); _c.commit()\nimport json,", "import json,")
    works(t)


def test_only_the_entry_in_use_is_excused_in_a_json_file(tmp_path):
    from nightkeep.data import Use, compare
    def write(name, **more):
        (tmp_path / name).mkdir()
        doc = {"jobs": [{"id": "a", "last": 1, "state": "on"}, {"id": "b", "last": 1, "state": "on"}]}
        for k, v in more.items():
            doc["jobs"]["ab".index(k[0])][k[2:]] = v
        (tmp_path / name / "jobs.json").write_text(json.dumps(doc))
        return tmp_path / name
    old, use = write("old"), Use()
    compare(old, write("today", a_last=2), [], [], use=use)
    use.learn = False
    found = [compare(old, write(f"new{i}", **m), [], [], use=use) for i, m in enumerate(
        [{"a_last": 2, "a_state": "busy"}, {"b_state": "busy"}, {"a_state": None}])]
    assert [bool(f) for f in found] == [False, True, True], found


@pytest.mark.parametrize("new, found, live", [
    ({"_note": "reworded", "jobs": [{"id": "a", "n": 1}, {"id": "b", "n": 1}]}, False, False),
    ({"_note": "", "jobs": [{"id": "a", "n": 1}, {"id": "b", "n": 1}]}, True, False),
    ({"_note": "x", "jobs": [{"id": "a", "n": 1}]}, True, False),            # one job done: ordinary when live, not in a rehearsal
    ({"_note": "x", "jobs": []}, True, True),
    ({"_note": "x", "jobs": [{"id": "a"}, {"id": "b", "n": 1}]}, True, True)])
def test_a_finished_job_may_leave_its_list_while_live(tmp_path, new, found, live):
    from nightkeep.data import compare, serious
    for d, doc in (("a", {"_note": "x", "jobs": [{"id": "a", "n": 1}, {"id": "b", "n": 1}]}), ("b", new)):
        (tmp_path / d).mkdir()
        (tmp_path / d / "jobs.json").write_text(json.dumps(doc))
    lost = compare(tmp_path / "a", tmp_path / "b", [], [])
    assert (bool(lost), bool(serious(lost))) == (found, live), lost


@pytest.mark.parametrize("change, found", [
    ("create table texts (h text primary key, body); insert into texts select 'h' || id, note from chat; alter table chat"
     " add column note_h; update chat set note_h = 'h' || id, note = null", False),
    ("create table texts (h text primary key, body); insert into texts select 'h' || id, 'gone' from chat; alter table chat"
     " add column note_h; update chat set note_h = 'h' || id, note = null", True),
    ("insert into lists values ('v2', 'new'); update chat set list = 'v2'; delete from lists where h = 'v1'", False),
    ("delete from lists where h = 'v1'", True),
    ("delete from lists where h = 'v1'; update chat set list = null", True)])
def test_shared_texts_may_move_behind_a_pointer(tmp_path, change, found):
    from nightkeep.data import compare_db, Use
    use = Use()
    for name, more in (("old", ""), ("used", "update chat set uses = 9"), ("new", change)):
        db = sqlite3.connect(tmp_path / name)
        db.executescript("create table chat (id integer primary key, uses, note, list); create table lists (h text primary key, body);"
                         "insert into lists values ('v1', 'old'), ('v0', 'other');"
                         f"insert into chat values (1, 1, 'long text', 'v1'), (2, 1, 'another', 'v1'); {more}")
        db.close()
    compare_db(tmp_path / "old", tmp_path / "used", [], use)
    use.learn = False
    lost = compare_db(tmp_path / "old", tmp_path / "new", [], use)
    assert bool(lost) == found, lost


def test_a_damaged_database_is_let_go(tmp_path):
    """Hermes refuses to start while another process still holds its deleted files."""
    from nightkeep.data import compare_db
    for name in "ab":
        db = sqlite3.connect(tmp_path / name)
        db.executescript("create table n (id integer primary key, body)")
        db.executemany("insert into n values (?, ?)", [(i, "x" * 500) for i in range(200)])
        db.commit()
        db.close()
    with open(tmp_path / "b", "r+b") as f:
        f.truncate(5000)
    keep = compare_db(tmp_path / "a", tmp_path / "b", [])
    held = [os.readlink(f"/proc/self/fd/{f}") for f in os.listdir("/proc/self/fd") if os.path.exists(f"/proc/self/fd/{f}")]
    assert keep and not [h for h in held if h.startswith(str(tmp_path))]


def test_a_program_that_stores_its_folder_finds_it_in_a_trial(toy):
    """Hermes refuses a chat of another home folder; every trial on a copy failed from the night it began to store that."""
    t = toy()
    t.config.write_text(t.config.read_text().replace("app.py $NK_DATA ", "app.py $NK_DATA_AS "))
    check = ("db.execute('create table if not exists home (path)')\n"
             "if any(p != data for p, in db.execute('select path from home')): sys.exit('profile_mismatch')\n"
             "db.execute('insert into home select ? where not exists (select 1 from home)', (data,)); db.commit()\n")
    t.edit("remember the folder", "app.py", "# MIGRATE", check + "# MIGRATE")
    assert t.night("n1")["outcome"] == "advanced"
    tip = t.commit("next", {"a": "1"})
    r = t.night("n2")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r["reason"]
    # what a trial writes under the real path stays in the copy
    t.edit("writes at start", "app.py", "# MIGRATE", "open(data + '/trial', 'a').write('x'); sys.exit('no')\n# MIGRATE")
    assert t.night("n3")["outcome"] == "held" and not (t.root / "data" / "trial").exists()
    works(t)


def test_downloads_are_linked_and_everything_else_is_copied(tmp_path):
    from nightkeep.data import copy
    for name in ("tools/node/bin", "notes/tools"):
        (tmp_path / "live" / name).mkdir(parents=True)
        (tmp_path / "live" / name / "f").write_text("x")
    copy(tmp_path / "live", tmp_path / "copy", [], ["tools/*"])
    same = [os.path.samefile(tmp_path / "live" / n / "f", tmp_path / "copy" / n / "f") for n in ("tools/node/bin", "notes/tools")]
    assert same == [True, False]


def test_a_trial_ends_with_the_updater(tmp_path):
    import signal
    import subprocess
    import time
    from nightkeep import inplace
    for name in ("copy", "real"):
        (tmp_path / name).mkdir()
    helper = f"import subprocess, sys, time; p = subprocess.Popen([sys.executable, {inplace.__file__!r}, {str(tmp_path / 'copy')!r}, " \
             f"{str(tmp_path / 'real')!r}, 'sleep', '60'], start_new_session=True); print(p.pid, flush=True); time.sleep(60)"
    p = subprocess.Popen([sys.executable, "-c", helper], stdout=subprocess.PIPE, text=True)
    trial = int(p.stdout.readline())
    time.sleep(1)
    if not os.path.exists(f"/proc/{trial}/cmdline") or b"sleep" not in Path(f"/proc/{trial}/cmdline").read_bytes():
        p.kill()
        pytest.skip("this system does not allow private mounts")
    p.send_signal(signal.SIGKILL)
    p.wait()
    time.sleep(1)
    state = Path(f"/proc/{trial}/stat")
    assert not state.exists() or ") Z" in state.read_text()


def test_locks_of_a_killed_git_do_not_stop_the_next_night(toy):
    t = toy()
    t.commit("one", {"a": "1"})
    t.night("n1")
    tip = t.commit("two", {"a": "2"})
    repo = t.root / "state" / "repo.git"
    for name in ("config.lock", "packed-refs.lock", "refs/nightkeep/upstream.lock", "HEAD.lock"):
        (repo / name).write_text("")
    for w in (repo / "worktrees").iterdir():
        (w / "index.lock").write_text("")
        (w / "locked").write_text("initializing")
    r = t.night("n2")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    works(t)


@pytest.mark.parametrize("seconds", [0.3, 0.6, 1, 1.6, 2.5, 4])
def test_killed_at_any_moment_of_a_night(toy, seconds):
    """Everything dies at once, as in a power cut; the service comes back by itself, the updater with its next night."""
    import signal
    import subprocess
    import time
    t = toy()
    tip = t.commit("next", {"a": "1"})
    p = subprocess.Popen([sys.executable, "-m", "nightkeep", "-c", str(t.config), "--night", "n1", "run"],
                         cwd=Path(__file__).resolve().parent.parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(seconds)
    for d in Path("/proc").glob("[0-9]*"):              # children sit in their own groups
        try:
            if str(t.root).encode() in (d / "environ").read_bytes() or \
                    str((d / "cwd").resolve()).startswith(str(t.root / "state")):
                os.kill(int(d.name), signal.SIGKILL)
        except OSError:
            pass
    p.kill()
    p.wait()
    r = t.night("n2")
    assert (r["outcome"], r["base"]) in (("advanced", tip), ("current", tip)), r
    works(t)


def test_a_model_that_refuses_to_start_is_tried_again_the_same_night(toy, tmp_path):
    """A usage limit is no verdict on the patch: code 75 asks for another try, and the night counts once."""
    flag = tmp_path / "limit"
    flag.write_text("")
    fix = f"import os,sys,re; sys.stdin.read()\nif os.path.exists({str(flag)!r}): sys.exit('usage limit')\n" \
          "s=open('greet.py').read(); s=re.sub(r'<{7}.*?>{7}[^\\n]*\\n','PREFIX = \"good day\"  # new\\n',s,flags=re.S); " \
          "open('greet.py','w').write(s)"
    t = toy(resolver(tmp_path, fix))
    tip = t.edit("touch same line", "greet.py", 'PREFIX = "hello"', 'PREFIX = "hello"  # new')
    assert [t.nk("--night", "n1", "run").returncode for _ in range(4)] == [75] * 4
    assert json.loads((t.root / "state" / "state.json").read_text())["held"] == 1
    flag.unlink()
    assert t.nk("--night", "n1", "run").returncode == 0
    assert json.loads((t.root / "state" / "nights" / "n1.json").read_text())["base"] == tip
    works(t)


def test_a_rehearsal_is_never_answered_by_another_program(toy):
    """A healthy stranger on the rehearsal port must not make a broken version look good."""
    import socket
    import subprocess
    import time
    t = toy()
    was = t.night("n0")["base"]
    port = int(re.search(r"^port = (\d+)", t.config.read_text(), re.M).group(1))
    ports = [port + 10 * i for i in range(5)]
    strangers = [subprocess.Popen([sys.executable, str(t.root / "app" / "app.py"), str(t.root / "data"), str(p)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for p in ports]
    try:
        for p in ports:
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", p), timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.1)
        t.edit("import error", "app.py", "import json,", "import nosuchmodule, json,")
        r = t.night("n1")
        assert r["base"] == was and "another program uses port" in r["reason"], r
        works(t)
    finally:
        for s in strangers:
            s.kill()
            s.wait()


def with_duty(t, tmp_path):
    (t.root / "duty" / "polite").mkdir(parents=True)
    (t.root / "duty" / "polite" / "test_old.py").write_text("def test_old():\n    from greet import PREFIX\n    assert 'day' in PREFIX\n")
    t.config.write_text(t.config.read_text().replace(
        "[limits]", f"[tests]\nduty_dir = \"{t.root}/duty\"\n"
        f"duty_test = \"PYTHONPATH=. {sys.executable} -m pytest -q -rfE -p no:cacheprovider $NK_TESTS\"\n[limits]"))


def test_promises_are_tested_and_then_guard_the_nights(toy, tmp_path):
    """The change says the name stays as typed at the end; only the test written for that notices when upstream drops it."""
    write = ("import sys; sys.stdin.read()\nfrom pathlib import Path\n"
             "Path('.nk/duty/polite/test_promises.py').write_text('def test_name_last():\\n    from greet import greeting\\n"
             "    assert greeting(\"ann\").upper().endswith(\"ANN\")\\n')\n"
             "Path('greet.py').write_text('broken')\n")      # whatever else it touches is thrown away
    t = toy(resolver(tmp_path, write))
    with_duty(t, tmp_path)
    r = t.nk("promises", "polite")
    assert r.returncode == 0 and "added test_promises.py" in r.stdout, r.stdout + r.stderr
    assert sorted(p.name for p in (t.root / "duty" / "polite").glob("*.py")) == ["test_old.py", "test_promises.py"]
    works(t)
    was = t.night("n0")["base"]
    t.edit("trailing words", "greet.py", 'PREFIX + " " + name', 'PREFIX + " " + name + ", welcome"')
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("held", was), r
    works(t)


def test_a_broken_promise_ends_the_long_trial_and_the_best_version_below_is_found(toy, tmp_path):
    """The slower tests run while the finished version is on trial. Once one fails, waiting on makes no sense, and
    the search for the newest good version has to look at that promise too."""
    t = toy(stay=60)
    with_duty(t, tmp_path)
    (t.root / "duty" / "polite" / "test_promises.py").write_text(
        "def test_name_last():\n    from greet import greeting\n    assert greeting('ann').upper().endswith('ANN')\n")
    t.commit("good 1", {"a": "1"})
    good = t.commit("good 2", {"a": "2"})
    t.edit("trailing words", "greet.py", 'PREFIX + " " + name', 'PREFIX + " " + name + ", welcome"')
    t.commit("later", {"a": "3"})
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", good), r
    assert [e["seconds"] for e in r["events"] if e["event"] == "kept_working"] == [pytest.approx(60, abs=6)]
    assert r["seconds"] < 110
    works(t)


@pytest.mark.parametrize("end", ["time.sleep(60)", "os._exit(3)"])
def test_a_test_run_that_never_names_its_failures_has_not_passed(toy, tmp_path, end):
    """Cut off at its time limit, a run of several files once counted as passed, because it had listed no failure."""
    t = toy()
    with_duty(t, tmp_path)
    (t.root / "duty" / "polite" / "test_slow.py").write_text(
        f"import os, time\ndef test_slow():\n    import greet\n    if os.path.exists(os.path.dirname(greet.__file__) + '/stuck'):\n        {end}\n")
    (t.root / "duty" / "polite" / "test_promises.py").write_text("def test_nothing():\n    pass\n")     # more than one file
    t.config.write_text(t.config.read_text().replace("[limits]", "[limits]\ntest_timeout = 6"))
    was = t.night("n0")["base"]
    t.commit("stuck", {"stuck": ""})
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("held", was) and "duty/polite/" in str(r["events"]), r
    works(t)


def test_yesterdays_bad_commit_is_tried_first(toy):
    """While upstream stays broken by the same commit, the search must not start over every night."""
    t = toy()
    t.commit("good", {"a": "0"})
    broken = t.edit("does not start", "app.py", "# MIGRATE", "raise SystemExit(1)")
    for i in range(20):
        t.commit(f"later {i}", {"a": str(i + 1)})
    assert t.night("n1")["outcome"] == "advanced"
    for i in range(20):
        t.commit(f"even later {i}", {"b": str(i)})
    r = t.night("n2")
    assert r["outcome"] == "held", r
    looked = [e["commit"] for e in r["events"] if e["event"] == "bisect"]
    assert looked[0] == broken[:12] and len(looked) == 4
    works(t)
    t.commit("repaired, and broken again by another", {"app.py": (t.up / "app.py").read_text().replace("raise SystemExit(1)", "# MIGRATE")})
    for i in range(20):
        good = t.commit(f"fine {i}", {"c": str(i)})
    t.edit("does not start either", "app.py", "# MIGRATE", "raise SystemExit(2)")
    for i in range(3):
        t.commit(f"last {i}", {"d": str(i)})
    r = t.night("n3")
    assert (r["outcome"], r["base"]) == ("advanced", good), r
    works(t)


def test_links_in_the_data_are_there_in_a_trial_and_lead_nowhere_else(tmp_path):
    from nightkeep.data import copy, go_back
    src, out = tmp_path / "data", tmp_path / "dotfiles"
    (src / "tools" / "py" / "bin").mkdir(parents=True)
    (out / "skills" / "one").mkdir(parents=True)
    (src / "tools" / "py" / "bin" / "python3.14").write_text("program")
    (src / "tools" / "py" / "bin" / "python3").symlink_to("python3.14")
    (src / "tools" / "now").symlink_to(src / "tools" / "py")            # absolute, but inside
    (out / "config.yaml").write_text("mine")
    (out / "skills" / "one" / "SKILL.md").write_text("mine")
    (src / "config.yaml").symlink_to(out / "config.yaml")
    (src / "skills").symlink_to(out / "skills")
    (src / "gone").symlink_to(tmp_path / "nothing")
    (src / "all").symlink_to(tmp_path)
    left = copy(src, tmp_path / "trial", [], ["tools/*"], follow=True)
    t = tmp_path / "trial"
    assert sorted(x.split(" ")[0] for x in left) == ["all", "gone"]
    assert (t / "tools" / "now" / "bin" / "python3").resolve() == t / "tools" / "py" / "bin" / "python3.14"
    for f in ("config.yaml", "skills/one/SKILL.md"):
        assert (t / f).read_text() == "mine"
        (t / f).write_text("changed by the trial")
    assert (out / "config.yaml").read_text() == (out / "skills" / "one" / "SKILL.md").read_text() == "mine"
    assert copy(src, tmp_path / "snap", [], ["tools/*"]) == []         # a snapshot keeps them as they are
    go_back(tmp_path / "snap", src, tmp_path / "failed", [], [])
    assert (src / "config.yaml").is_symlink() and (src / "skills").is_symlink() and (src / "config.yaml").read_text() == "mine"


def test_a_command_can_be_stopped(tmp_path):
    from nightkeep.util import run
    stop = threading.Event()
    threading.Timer(1, stop.set).start()
    r = run("echo so far; sleep 30", cwd=tmp_path, timeout=20, stop=stop)
    assert not r.ok and r.timed_out and "so far" in r.out and r.seconds < 5
    r = run("seq 1 200000; exit 3", cwd=tmp_path, timeout=20, stop=threading.Event())
    assert r.code == 3 and r.out.endswith("200000\n") and not r.timed_out


def test_a_promise_test_that_fails_today_is_not_kept(toy, tmp_path):
    write = ("import sys; sys.stdin.read()\nopen('.nk/duty/polite/test_promises.py','w')"
             ".write('def test_wrong():\\n    assert False\\n')\n")
    t = toy(resolver(tmp_path, write))
    with_duty(t, tmp_path)
    r = t.nk("promises", "polite")
    assert r.returncode == 1 and "none was kept" in r.stdout, r.stdout + r.stderr
    assert [p.name for p in (t.root / "duty" / "polite").glob("*.py")] == ["test_old.py"]


# -- looking for promises that no test covers -----------------------------------------------------------------
WELCOME = ('def greeting(name):\n', 'def welcome(name):\n    return PREFIX + " " + name + ", welcome"\n\n\ndef greeting(name):\n')
PROBE = '''import greet


def test_known_way_is_loud():
    assert greet.greeting("bob") == greet.greeting("bob").upper()


def test_new_way_is_loud():
    if not hasattr(greet, "welcome"):
        return
    assert greet.welcome("bob") == greet.welcome("bob").upper()
'''
MEND = "s = open('greet.py').read(); open('greet.py', 'w').write(s.replace('name + \", welcome\"', '(name + \", welcome\").upper()')" \
       ".replace('return PREFIX + \" \" + (', 'return PREFIX.upper() + \" \" + ('))\n"


def prober(tmp_path, probe=PROBE, repair=MEND, none="SUMMARY: found one"):
    """A model that proposes `probe`, and does `repair` when asked to repair. Notes what it was asked, and for how much."""
    return resolver(tmp_path, f'''import json, os, re, sys
task = sys.stdin.read()
kind = "probe" if "A program judges it" in task else "repair"
open({str(tmp_path / 'calls')!r}, "a").write(kind + " " + os.environ["NK_BUDGET_USD"] + "\\n")
if kind == "probe":
    where, text = re.search(r"Write one new file, (\\S+),", task)[1], {probe!r} if "patch 'shout'" in task else ""
    open("greet.py", "a").write("broken(")         # whatever else it touches is thrown away
    if text.startswith("exit"):
        sys.exit(text)
    if text:
        open(where, "w").write(text)
    print(json.dumps({{"total_cost_usd": 0.3, "result": {none!r}}}))
else:
    said = "SUMMARY: mended"
    exec({repair!r})
    print(json.dumps({{"total_cost_usd": 0.2, "result": said}}))
''')


def probing_toy(toy, tmp_path, stay=0, **how):
    t = toy(prober(tmp_path, **how), stay)
    with_duty(t, tmp_path)
    (t.root / "duty" / "shout").mkdir()
    (t.root / "duty" / "shout" / "test_loud.py").write_text("def test_loud():\n    from greet import greeting\n    assert greeting('x').isupper()\n")
    return t


def calls(tmp_path, kind):
    p = tmp_path / "calls"
    return [ln.split()[1] for ln in p.read_text().splitlines() if ln.startswith(kind)] if p.exists() else []


def kept_probes(t):
    return sorted(p.name for p in (t.root / "app" / ".nk" / "duty" / "shout").glob("*probing*.py"))


def verdicts(r):
    return [e["verdict"] for e in r["events"] if e["event"] == "probed"]


def test_a_new_way_around_a_patch_is_proved_repaired_and_watched_from_then_on(toy, tmp_path):
    t = probing_toy(toy, tmp_path)
    tip = t.edit("a longer greeting", "greet.py", *WELCOME)
    r = t.night("n1")
    assert (r["outcome"], r["base"], r["patches"]["shout"]) == ("advanced", tip, "repaired"), r
    assert "evidence" in verdicts(r) and kept_probes(t) == ["test_probing_n1_shout.py"]
    assert "welcome\").upper()" in (t.root / "app" / "greet.py").read_text() and "broken(" not in (t.root / "app" / "greet.py").read_text()
    works(t)
    asked = len(calls(tmp_path, "probe"))
    tip = t.commit("nothing near", {"a": "1"})
    r = t.night("n2")
    assert (r["base"], r["spend_usd"], len(calls(tmp_path, "probe"))) == (tip, 0, asked), "no patch is near, so no money is spent"
    assert kept_probes(t) == ["test_probing_n1_shout.py"]
    works(t)


@pytest.mark.parametrize("probe,verdict", [
    ("", "no test"),
    (PROBE.replace("known_way", "other"), "it does not have both"),
    (PROBE.replace("    if not hasattr(greet, \"welcome\"):\n        return\n", ""), "it does not pass on the version running today"),
    (PROBE.replace("== greet.welcome(\"bob\").upper()", "!= \"\""), "it passes on tonight's version"),
    (PROBE.replace("greet.welcome(\"bob\").upper()", "greet.nosuch()"), "it fails with an error, not with an assertion"),
    (PROBE.replace("greet.greeting(\"bob\") ==", "hasattr(greet, 'welcome') or greet.greeting(\"bob\") !="), "it does not pass on the version"),
    (PROBE.replace("    assert greet.greeting(\"bob\") ==", "    assert not hasattr(greet, 'welcome') and greet.greeting(\"bob\") =="),
     "the promise cannot be shown on the known way either"),
    (PROBE.replace("greet.greeting(\"bob\") == greet.greeting(\"bob\").upper()", "\"bob\" in greet.greeting(\"bob\").lower()")
     .replace("== greet.welcome(\"bob\").upper()", "== \"hi\""), "upstream does the same without the patch"),
])
def test_only_a_test_that_proves_something_counts(toy, tmp_path, probe, verdict):
    t = probing_toy(toy, tmp_path, probe=probe)
    tip = t.edit("a longer greeting", "greet.py", *WELCOME)
    r = t.night("n1")
    assert (r["outcome"], r["base"], set(r["patches"].values())) == ("advanced", tip, {"kept"}), r
    assert verdicts(r)[0].startswith(verdict), verdicts(r)
    assert not kept_probes(t) and not calls(tmp_path, "repair")
    works(t)


@pytest.mark.parametrize("how", [
    {"probe": "exit usage limit"},                                  # does not start
    {"repair": "sys.exit('usage limit')"},                          # finds something, and then the limit is reached
    {"repair": "said = 'SUMMARY: NOT PROMISED: the description speaks of greetings only'"}])
def test_a_probe_that_leads_nowhere_changes_nothing(toy, tmp_path, how):
    t = probing_toy(toy, tmp_path, **how)
    tip = t.edit("a longer greeting", "greet.py", *WELCOME)
    r = t.night("n1")
    assert (r["outcome"], r["base"], r["try_again"], set(r["patches"].values())) == ("advanced", tip, "", {"kept"}), r
    assert not kept_probes(t) and len(calls(tmp_path, "probe")) == (1 if "probe" in how else 2)
    assert (t.root / "state" / "probing" / "shout" / "test_probing_n1_shout.py").exists() == ("repair" in how)
    works(t)


def test_a_probe_nobody_can_satisfy_holds_updates_for_three_nights_only(toy, tmp_path):
    t = probing_toy(toy, tmp_path, repair="pass")
    good = t.commit("good", {"a": "1"})
    t.edit("a longer greeting", "greet.py", *WELCOME)
    tip = t.commit("later", {"a": "2"})
    r = t.night("n1")
    assert (r["outcome"], r["base"]) == ("advanced", good) and "a longer greeting" in r["reason"], r
    assert [t.night(f"n{i}")["base"] for i in (2, 3)] == [good, good]
    r = t.night("n4")
    assert (r["outcome"], r["base"]) == ("advanced", tip), r
    assert "held back updates on 3 nights" in r["asked"][0] and not kept_probes(t)
    works(t)


def test_a_proven_break_without_time_for_its_repair_keeps_the_running_version(toy, tmp_path, monkeypatch):
    from nightkeep.config import Config
    from nightkeep.engine import Engine
    t = probing_toy(toy, tmp_path)
    was = t.night("n0")["base"]
    t.edit("a longer greeting", "greet.py", *WELCOME)
    look = Engine.probe

    def slowly(self, *a):
        found = look(self, *a)
        self.deadline = min(self.deadline, time.time() + 200)
        return found
    monkeypatch.setattr(Engine, "probe", slowly)
    Engine(Config.load(t.config), "n1").run_night()
    monkeypatch.undo()
    r = json.loads((t.root / "state" / "nights" / "n1.json").read_text())
    assert (r["outcome"], r["base"]) == ("held", was) and "evidence" in verdicts(r), r
    works(t)
    r = t.night("n2")       # the proof was kept, so the next night starts with the repair
    assert (r["outcome"], r["patches"]["shout"]) == ("advanced", "repaired"), r
    works(t)


def test_a_night_over_its_time_ends_by_itself_and_its_repair_is_not_paid_twice(toy, tmp_path, monkeypatch):
    import time

    from nightkeep.config import Config
    from nightkeep.engine import Engine
    fix = "import sys,re; sys.stdin.read(); open(sys.argv[0]+'.n','a').write('x'); s=open('greet.py').read(); " \
          "s=re.sub(r'<{7}.*?>{7}[^\\n]*\\n','PREFIX = \"good day\"  # new\\n',s,flags=re.S); open('greet.py','w').write(s)"
    t = toy(resolver(tmp_path, fix))
    was = t.night("n0")["base"]
    tip = t.edit("touch same line", "greet.py", 'PREFIX = "hello"', 'PREFIX = "hello"  # new')
    proof = Engine.pass_without

    def slowly(self, *a):
        found = proof(self, *a)
        self.deadline = time.time() - 1
        return found
    monkeypatch.setattr(Engine, "pass_without", slowly)
    Engine(Config.load(t.config), "n1").run_night()
    monkeypatch.undo()
    r = json.loads((t.root / "state" / "nights" / "n1.json").read_text())
    assert (r["outcome"], r["base"], r["reason"]) == ("held", was, "the night is over"), r
    assert not [e for e in r["events"] if e["event"] in ("bisect", "switched")]
    works(t)
    r = t.night("n2")
    assert (r["outcome"], r["base"], r["patches"]["polite"]) == ("advanced", tip, "repaired"), r
    assert (tmp_path / "resolver.py.n").read_text() == "x"
    works(t)


@pytest.mark.parametrize("line", [r"^(?:FAILED|ERROR)\s+(\S+)", r"^(?:FAILED|ERROR)\s+\S+::(\S+)"])
def test_which_of_several_patches_has_tests_that_prove_nothing(toy, line):
    """Also where the list of failures names no files."""
    from nightkeep.config import Config
    from nightkeep.engine import Engine, Tree
    t = toy()
    t.night("n0")
    e = Engine(Config.load(t.config), "n1")
    e.cfg.failed_line = line
    cur = e.state["current"]
    tree = Tree(Path(cur["release"]), cur["commit"])
    files = {n: [f"tests/test_{n}.py", "greet.py"] for n in ("polite", "shout")}
    assert e.pass_without(tree, cur["base"], ["polite", "shout"], files) == []
    (tree.path / files["polite"][0]).write_text("def test_polite():\n    pass\n")
    assert e.pass_without(tree, cur["base"], ["polite", "shout"], files) == ["polite"]
    assert not e.repo.git("status", "--porcelain", cwd=e.pure.path).strip()


def test_what_there_was_no_time_to_look_at_is_looked_at_on_the_next_night(toy, tmp_path):
    t = probing_toy(toy, tmp_path)
    t.config.write_text(t.config.read_text() + "probe_seconds = 0\n")
    t.edit("a longer greeting", "greet.py", *WELCOME)
    r = t.night("n1")
    assert r["outcome"] == "advanced" and not calls(tmp_path, "probe") and not kept_probes(t), r
    t.config.write_text(t.config.read_text().replace("probe_seconds = 0", ""))
    tip = t.commit("nothing near", {"a": "1"})
    r = t.night("n2")
    assert (r["outcome"], r["base"], r["patches"]["shout"]) == ("advanced", tip, "repaired"), r
    assert "evidence" in verdicts(r) and kept_probes(t) == ["test_probing_n2_shout.py"]
    works(t)
    asked = len(calls(tmp_path, "probe"))
    t.commit("nothing near either", {"a": "2"})
    assert t.night("n3")["outcome"] == "advanced" and len(calls(tmp_path, "probe")) == asked
    works(t)


def test_probing_keeps_to_its_share_and_can_be_switched_off(toy, tmp_path):
    t = probing_toy(toy, tmp_path, probe="", none="SUMMARY: NONE: fine")
    t.config.write_text(t.config.read_text() + "probe_usd = 0.4\n")
    t.edit("a longer greeting", "greet.py", *WELCOME)
    assert t.night("n1")["spend_usd"] == 0.3
    assert calls(tmp_path, "probe") == ["0.20"]         # half of it for one patch; what is left is too little for another
    t.config.write_text(t.config.read_text().replace("probe_usd = 0.4", "probe_usd = 0"))
    t.edit("longer still", "greet.py", ", welcome", ", welcome back")
    assert (t.night("n2")["outcome"], len(calls(tmp_path, "probe"))) == ("advanced", 1)
