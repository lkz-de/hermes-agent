"""Copies of live data, loss detection, snapshots, and going back without losing new rows."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

MAGIC = b"SQLite format 3\0"
SIDE = ("-wal", "-shm", "-journal")
JSON_LIMIT = 8_000_000
# An empty field that gets filled in has lost nothing, except where the filling itself says that the row is over.
EMPTY = (None, "", b"", "{}", "[]", "null", '""')
HIDING = ("*delete*", "*archive*", "*hidden*", "*disable*", "*trash*", "*remove*", "*revoke*", "*suspend*")
CLOSING = (*HIDING, "*ended*", "*end_reason*", "*expire*", "*closed*", "*cancel*", "*superseded*", "*pruned*", "*finished*")
SHOWING = ("enabled", "is_enabled", "visible", "is_visible")
# Where frameworks note which schema changes they made (knex, Django, Alembic, Rails, Prisma, Flyway, goose, ...).
# These rows belong to the schema, not to the owner: carried into an older schema they would make the next update skip
# a change that is not there.
LEDGERS = ("*migration", "*migrations", "*migrations_lock", "*migration_version*", "*migration_history*", "alembic_version*",
           "*schema_version*", "*schema_history*", "*db_version*", "databasechangelog*")
# The same note as one entry among others: a row of a settings table, a field of a JSON file.
VERSION = re.compile(r"^/?version$|(schema|db|database|config|migration)[_. -]?version$", re.I)
# What search indexes keep beside a virtual table. Any other table with such a prefix is the owner's.
SHADOW = re.compile(r"_(content|data|idx|docsize|config|segments|segdir|stat|node|parent|rowids?|info|chunks|auxiliary"
                    r"|vector_chunks\d+|metadata\w*)$")
NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?")         # 007 and +49 are names, not numbers


class Use:
    """The entries that ordinary use touches. Filled while the version running today is compared (`learn`), then asked
    about another version: a new value there comes from using the entry, not from damage to what is stored."""

    def __init__(self):
        self.rows, self.learn, self.file = set(), True, ""

    def excuses(self, entry: str, name: str, new) -> bool:
        """An emptied field, or one that says which chat, user or file this is, is never excused."""
        spot = (self.file, entry)
        if self.learn:
            self.rows.add(spot)
            return False
        return spot in self.rows and _norm(new) not in EMPTY and not IDENTITY.search(name)


GROWS = re.compile(r"((^|[_./])(last|updated|modified|seen|accessed|touched|heartbeat)(_|$)[a-z_]*|(_|^)(count|total)s?)$", re.I)
LIMIT = re.compile(r"(^|_)(max|capacity|limit)(_|$)", re.I)      # room the program gives itself
REMARK = re.compile(r"/(_[^/]*|\$schema|//[^/]*)$")            # "_README", "_comment": the program's own note to a reader
IDENTITY = re.compile(r"(id|key|path|token|secret|password|url)$", re.I)


def is_sqlite(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return f.read(16) == MAGIC
    except OSError:
        return False


def files(root: Path, exclude: list[str]):
    """Relative paths of the regular files worth keeping."""
    for d, dirs, names in os.walk(root):
        rel = Path(d).relative_to(root)
        dirs[:] = [x for x in dirs if not (Path(d) / x).is_symlink() and not skipped(rel / x, exclude)]
        for n in names:
            p = Path(d) / n
            if p.is_file() and not p.is_symlink() and not skipped(rel / n, exclude) and not n.endswith(SIDE):
                yield rel / n


def skipped(rel: Path, exclude) -> bool:
    return any(fnmatch.fnmatch(str(rel), e) or fnmatch.fnmatch(rel.name, e) for e in exclude)


def link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def copy(src: Path, dst: Path, exclude: list[str], link: list[str] = (), follow: bool = False) -> list[str]:
    """A consistent copy: databases through SQLite's own backup, so a running service is fine. Returns what was left out.

    `link` names downloaded programs that nobody changes in place: they are linked and take no space. Symbolic links stay
    links. With `follow`, for a trial, those that lead out of `src` become copies, or the trial could change the originals."""
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, mode=0o700)
    for d, dirs, _ in os.walk(src):
        rel = Path(d).relative_to(src)
        dirs[:] = [x for x in dirs if not skipped(rel / x, exclude) and not (Path(d) / x).is_symlink()]
        (dst / rel).mkdir(exist_ok=True)
    for rel in files(src, exclude):
        if is_sqlite(src / rel):
            backup_db(src / rel, dst / rel)
        elif skipped(rel, link):
            link_or_copy(src / rel, dst / rel)
        else:
            shutil.copy2(src / rel, dst / rel)
    left_out, top = [], src.resolve()
    for d, dirs, names in os.walk(src):
        rel = Path(d).relative_to(src)
        dirs[:] = [x for x in dirs if not skipped(rel / x, exclude)]
        for at in (rel / n for n in (*dirs, *names) if (Path(d) / n).is_symlink() and not skipped(rel / n, exclude)):
            real = (src / at).resolve()
            if follow and real.is_relative_to(top):
                os.symlink(os.path.relpath(real.relative_to(top), at.parent), dst / at)
            elif not follow or skipped(at, link):
                os.symlink(os.readlink(src / at), dst / at)
            elif real.is_file():
                backup_db(real, dst / at) if is_sqlite(real) else shutil.copy2(real, dst / at)
            elif real.is_dir() and not top.is_relative_to(real) and small(real):
                copy(real, dst / at, exclude)
            else:
                left_out.append(f"{at} -> {real}")
    return left_out


def small(folder: Path, limit: int = 1 << 30) -> bool:
    for d, _, names in os.walk(folder):
        limit -= sum(os.lstat(os.path.join(d, n)).st_size for n in names)
        if limit < 0:
            return False
    return True


def backup_db(src: Path, dst: Path) -> None:
    a = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    b = sqlite3.connect(dst)
    try:
        a.backup(b)
    finally:
        b.close()
        a.close()
    shutil.copymode(src, dst)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(c, schema: str) -> dict[str, str]:
    rows = c.execute(f"select name, sql from {schema}.sqlite_master where type='table'").fetchall()
    virtual = [n for n, s in rows if s and s.upper().startswith("CREATE VIRTUAL")]
    return {n: s or "" for n, s in rows if not n.startswith("sqlite_") and n not in virtual
            and not any(n.startswith(v) and SHADOW.fullmatch(n[len(v):]) for v in virtual)}


def _columns(c, schema: str, table: str):
    info = c.execute(f"pragma {schema}.table_xinfo({_q(table)})").fetchall()
    return [r[1] for r in info], [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]


def compare_db(old: Path, new: Path, ignore: list[str], use: Use | None = None) -> dict[str, int]:
    """What the rows of `old` lost on the way to `new`: {'table: lost': n, 'table.column: changed': n}."""
    found: dict[str, int] = {}
    c = None
    try:
        c = sqlite3.connect(f"file:{new}?mode=ro", uri=True, timeout=30)
        c.text_factory = bytes
        c.execute("attach ? as old", (f"file:{old}?mode=ro",))
        state = c.execute("pragma main.quick_check(1)").fetchone()[0]
        if state not in (b"ok", "ok"):
            return {"database: damaged": 1}
        c.text_factory = str
        def lost_here(a, b, name, row, entry):
            return int(not (use and use.excuses(entry, name, b)) and _value_lost(a, b, name, row))
        c.create_function("nk_lost", 5, lost_here)
        c.create_function("nk_moved", 2, _value_lost)
        c.create_function("nk_shuts", 2, _shuts)
        before, after = _tables(c, "old"), _tables(c, "main")
        for t, sql in before.items():
            if any(fnmatch.fnmatch(t, i) for i in ignore):
                continue
            rows = c.execute(f"select count(*) from old.{_q(t)}").fetchone()[0]
            if not rows:
                continue
            ledger = any(fnmatch.fnmatch(t.lower(), i) for i in LEDGERS)
            if t not in after:
                if not (any(fnmatch.fnmatch(n.lower(), i) for n in after if n not in before for i in LEDGERS) if ledger else
                        any(_rows_lost(c, t, n, before, after, ignore) == {} for n in after
                            if set(_columns(c, "old", t)[0]) & set(_columns(c, "main", n)[0]) and _grew(c, n, before))):
                    found[f"{t}: table gone"] = rows
                continue
            if ledger:
                found.update(_ledger_back(c, t))
                continue
            found.update(_rows_lost(c, t, t, before, after, ignore))
            if c.execute(f"pragma old.foreign_key_list({_q(t)})").fetchone():
                more = _dangling(c, "main", t) - _dangling(c, "old", t)
                if more > 0:
                    found[f"{t}: points nowhere"] = more
    except sqlite3.Error as e:
        found[f"database: unreadable ({e})"] = 1
    finally:
        if c:
            c.close()       # an open file would keep some services from starting after the database is put back
    return found


def _rows_lost(c, t: str, n: str, before: dict, after: dict, ignore: list[str]) -> dict[str, int]:
    """What the rows of the old table `t` lost in the new table `n`, which is the same one, renamed or merged into."""
    found: dict[str, int] = {}
    cols, key = _columns(c, "old", t)
    now, new_key = _columns(c, "main", n)
    rows, left = (c.execute(f"select count(*) from {x}").fetchone()[0] for x in (f"old.{_q(t)}", f"main.{_q(n)}"))
    common = [x for x in cols if x in now and not any(fnmatch.fnmatch(f"{t}.{x}", i) for i in ignore)]
    pairs = [(k, next((y for y in [k, *new_key, *now] if y == k and k in now or y not in cols and not c.execute(
        f"select {_q(k)} from old.{_q(t)} except select {_q(y)} from main.{_q(n)} limit 1").fetchone()), None)) for k in key]
    if not key and "WITHOUT ROWID" not in after[n].upper():
        pairs = [("rowid", "rowid")]
    if not pairs or any(y is None for _, y in pairs):       # the key is gone: the rows have to be there in any order
        names = ",".join(map(_q, common)) or "1"
        missing = c.execute(f"select count(*) from (select {names} from old.{_q(t)} except "
                            f"select {names} from main.{_q(n)})").fetchone()[0]
        gone = [x for x in cols if x not in now and x not in key and _used(c, t, x)]
        return {**({f"{t}: lost": max(missing, rows - left)} if missing or left < rows else {}),
                **{f"{t}.{x}: column gone": rows for x in gone}}
    k0, y0 = pairs[0]
    join = f"from old.{_q(t)} o left join main.{_q(n)} n on " + " and ".join(f"o.{_q(a)} = n.{_q(b)}" for a, b in pairs)
    here = f"{join} where n.{_q(y0)} is not null"
    row = f"o.{_q(k0)}" if len(key) == 1 else "''"
    entry = f"{_s(t)} || " + " || ".join(f"'|' || quote(o.{_q(a)})" for a, _ in pairs)
    lost = c.execute(f"select count(*) {join} where n.{_q(y0)} is null and o.{_q(k0)} is not null").fetchone()[0]
    if lost and not (len(pairs) == 1 and _let_go(c, t, k0, n, y0, before, after)):
        found[f"{t}: lost"] = lost
    for i in range(0, len(common), 50):
        part = common[i:i + 50]                             # the + keeps SQLite from taking '007' for 7
        sums = ",".join(f"coalesce(sum(case when +o.{_q(x)} is +n.{_q(x)} collate binary then 0 "
                        f"else nk_lost(o.{_q(x)}, n.{_q(x)}, {_s(f'{t}.{x}')}, {row}, {entry}) end),0)" for x in part)
        found.update({f"{t}.{x}: changed": h for x, h in zip(part, c.execute(f"select {sums} {here}").fetchone()) if h})
    if rows == left == 1:                                   # the program's own bounds, kept in one row, may get wider
        for x in filter(LIMIT.search, common):
            if c.execute(f"select 1 {here} and typeof(o.{_q(x)}) = 'integer' and typeof(n.{_q(x)}) = 'integer' "
                         f"and n.{_q(x)} > o.{_q(x)} and o.{_q(x)} > 0").fetchone():
                found.pop(f"{t}.{x}: changed", None)
    if found and not key and left >= rows and set(cols) <= set(now):        # a rebuild numbers the rows anew
        names = ",".join(map(_q, cols))
        if not c.execute(f"select {names} from old.{_q(t)} except select {names} from main.{_q(n)} limit 1").fetchone():
            return {}
    fresh, renamed = [y for y in now if y not in cols], set()
    for x in cols:
        if x not in now and x not in key and _used(c, t, x):
            to = [y for y in fresh if not c.execute(f"select 1 {here} and o.{_q(x)} is not null and o.{_q(x)} <> '' and "
                                                    f"nk_moved(o.{_q(x)}, n.{_q(y)}) limit 1").fetchone()]
            if _closing(x) or x.lower() in SHOWING:
                renamed.update(to)
            if not to and not (len(key) == 1 and _elsewhere(c, t, k0, x, before, after)):
                found[f"{t}.{x}: column gone"] = rows
    for x in cols:
        hits = found.get(f"{t}.{x}: changed") or found.get(f"{t}.{x}: column gone")
        if hits and x not in key:
            moved, other = _by_pointer(c, x, x in now, here, k0, fresh, before, after)
            if moved and x in now and hits > moved:
                found[f"{t}.{x}: changed"] = hits - moved
            elif moved and not other:
                found.pop(f"{t}.{x}: changed", None), found.pop(f"{t}.{x}: column gone", None)
    for y in fresh:
        if (_closing(y, HIDING) or y.lower() in SHOWING) and y not in renamed and not _closing(t) and lost < rows \
                and not c.execute(f"select 1 {here} and not nk_shuts({_s(y)}, n.{_q(y)}) limit 1").fetchone():
            found[f"{t}.{y}: hides every row"] = rows
    return found


def _by_pointer(c, x: str, stays: bool, here: str, k0: str, fresh: list[str], before: dict, after: dict) -> tuple[int, int]:
    """(rows, rows without) whose value of `x` now stands in a new table, and a new column of the row leads to it."""
    left = f"{here} and o.{_q(x)} is not null and o.{_q(x)} <> ''" + (f" and (n.{_q(x)} is null or n.{_q(x)} = '')" if stays else "")
    for y in fresh:
        some = c.execute(f"select o.{_q(x)}, n.{_q(y)} {left} and n.{_q(y)} is not null limit 1").fetchone()
        for m in after if some else ():
            if m not in before:
                cols = _columns(c, "main", m)[0]
                for v, k in ((v, k) for v in cols for k in cols if v != k):
                    if c.execute(f"select 1 from main.{_q(m)} where {_q(v)} = ? and {_q(k)} = ? limit 1", some).fetchone():
                        there = f"exists (select 1 from main.{_q(m)} r where r.{_q(k)} = n.{_q(y)} and r.{_q(v)} = o.{_q(x)})"
                        good, bad = c.execute(f"select coalesce(sum({there}), 0), coalesce(sum(not {there}), 0) {left}").fetchone()
                        return good, bad
    return 0, 0


def _let_go(c, t: str, k: str, n: str, y: str, before: dict, after: dict) -> bool:
    """Were the missing rows there only for rows that now point to another row of the same table?
    Whether that new pointer is a loss is judged where it stands."""
    gone = f"select {_q(k)} from old.{_q(t)} except select {_q(y)} from main.{_q(n)}"
    one = c.execute(gone + " limit 1").fetchone()[0]
    for r in before:
        if r == t or r not in after:
            continue
        cols, key = _columns(c, "old", r)
        now = _columns(c, "main", r)[0]
        if len(key) != 1 or key[0] not in now:
            continue
        for z in (z for z in cols if z in now and z not in key):
            if c.execute(f"select 1 from old.{_q(r)} where {_q(z)} = ? limit 1", (one,)).fetchone():
                users = f"from old.{_q(r)} o left join main.{_q(r)} u on u.{_q(key[0])} = o.{_q(key[0])} where o.{_q(z)}"
                if not c.execute(f"{gone} except select {_q(z)} from old.{_q(r)} limit 1").fetchone() \
                        and not c.execute(f"select 1 {users} in ({gone}) and (u.{_q(z)} is null or not exists "
                                          f"(select 1 from main.{_q(n)} m where m.{_q(y)} = u.{_q(z)})) limit 1").fetchone():
                    return True
    return False


def _grew(c, n: str, before: dict) -> bool:
    """An older table can only have taken rows in if it has more of them now."""
    return n not in before or c.execute(f"select (select count(*) from main.{_q(n)}) > (select count(*) from old.{_q(n)})").fetchone()[0]


def _s(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _closing(name: str, which=CLOSING) -> bool:
    return any(fnmatch.fnmatch(re.split(r"[./]", name.lower())[-1], i) for i in which)


def _shuts(name: str, value) -> bool:
    """Does this value, in a field that is new, put an old entry out of sight?"""
    v = _norm(value)
    if name.lower() in SHOWING:
        return v in (0, "0")
    return _closing(name, HIDING) and (v in (1, "1") or 1e8 < (_moment(v) or (0,))[0] < time.time())


def _used(c, t: str, x: str) -> bool:
    """Does the column hold anything but its default (without one: 0)? If not, nobody ever used it."""
    default = next((r[4] for r in c.execute(f"pragma old.table_xinfo({_q(t)})") if r[1] == x), None)
    return bool(c.execute(f"select 1 from old.{_q(t)} where {_q(x)} is not null and {_q(x)} <> '' "
                          f"and {_q(x)} is not ({default or 0}) limit 1").fetchone())


def _elsewhere(c, t: str, key: str, x: str, before: dict, after: dict) -> bool:
    """Did a column move to a new table or a new column of another one, each value still beside the key of its row?"""
    pairs = f"select {_q(key)}, {_q(x)} from old.{_q(t)} where {_q(x)} is not null and {_q(x)} <> ''"
    k, v = c.execute(pairs + " limit 1").fetchone()
    for n in after:
        now, had = _columns(c, "main", n)[0], _columns(c, "old", n)[0] if n in before else []
        names = ",".join(map(_q, now))
        hits = c.execute(f"select {names} from main.{_q(n)} where ? in ({names}) and ? in ({names}) limit 20", (k, v))
        for z, y in {(z, y) for r in hits.fetchall() for z, a in zip(now, r) for y, b in zip(now, r)
                     if z != y and y not in had and (a, b) == (k, v)}:
            if not c.execute(f"{pairs} except select {_q(z)}, {_q(y)} from main.{_q(n)} limit 1").fetchone():
                return True
    return False


def _dangling(c, schema: str, t: str) -> int:
    """Rows of `t` whose declared foreign key leads to no row."""
    try:
        return len(c.execute(f"pragma {schema}.foreign_key_check({_q(t)})").fetchall())
    except sqlite3.Error:                                   # the other table has no such key any more
        return c.execute(f"select count(*) from {schema}.{_q(t)}").fetchone()[0]


def _ledger_back(c, t: str) -> dict[str, int]:
    """A migration moves its own ledger forward: other rows and higher numbers are its job. Emptied or lower is not."""
    if not c.execute(f"select count(*) from main.{_q(t)}").fetchone()[0]:
        return {f"{t}: lost": c.execute(f"select count(*) from old.{_q(t)}").fetchone()[0]}
    now, _ = _columns(c, "main", t)
    for x in _columns(c, "old", t)[0]:
        if "version" in x.lower() and x in now:
            was, is_ = (c.execute(f"select max({_q(x)}) from {s}.{_q(t)} where typeof({_q(x)}) in ('integer', 'real')")
                        .fetchone()[0] for s in ("old", "main"))
            if was is not None and is_ is not None and is_ < was:
                return {f"{t}.{x}: went back": 1}
    return {}


def _paths(value, at="") -> dict:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            out.update(_paths(v, f"{at}/{k}"))
        return out or {at: "{}"}
    if isinstance(value, list):
        out = {}
        for i, v in enumerate(value):
            tag = next((str(v[k]) for k in ("id", "job_id", "name", "key") if v.get(k)), str(i)) \
                if isinstance(v, dict) else str(i)
            out.update(_paths(v, f"{at}[{tag}]"))
        return out or {at: "[]"}
    return {at: value}


def _entry(path: str) -> str:
    """The entry of a JSON file that a path belongs to: /jobs[7]/last_run is about /jobs[7]."""
    return re.match(r"(/[^/\[]*)?(\[[^\]]*\])?", path).group()


def _json_lost(old, new) -> dict[str, str]:
    """{path: gone or changed}. A text in a list may take another place in it."""
    a, b = _paths(old), _paths(new)
    texts = {(p.rpartition("[")[0], v) for p, v in b.items() if p.endswith("]") and isinstance(v, str)}
    lost = [p for p, v in a.items() if not (REMARK.search(p) and b.get(p) not in EMPTY)
            and not (p.endswith("]") and isinstance(v, str) and (p.rpartition("[")[0], v) in texts)
            and _value_lost(v, b.get(p), p)]
    entries: dict[str, set] = {}
    for p in a:
        e = p.rpartition("/")[0]
        if e.endswith("]"):
            entries.setdefault(e.rpartition("[")[0], set()).add(e)
    for p, v in b.items():
        e, _, field = p.rpartition("/")
        if p not in a and _shuts(field, v) and e in (all_ := entries.get(e.rpartition("[")[0], ())) \
                and all(_shuts(field, b.get(f"{x}/{field}")) for x in all_):
            lost.append(p)
    # a finished one-time job leaves its list: one whole entry, or a minority of them
    kept = {e for p in b for e in [p.rpartition("/")[0]]}
    left = {}
    for lst, those in entries.items():
        away = {e for e in those if e not in kept}
        if (len(away) == 1 or 2 * len(away) < len(those)) and any(p == lst or p.startswith(lst + "[") for p in b):
            left.update(dict.fromkeys(away))
    return {p: "changed" if p in b else "entry left" if any(p.startswith(e + "/") for e in left) else "gone" for p in lost}


def _norm(x):
    """One notation for text and bytes, true and 1, JSON quotes, line ends and blanks around."""
    if isinstance(x, bytes):
        try:
            x = x.decode()
        except UnicodeDecodeError:
            return x
    if not isinstance(x, str):
        return x
    x = x.strip().replace("\r\n", "\n")
    if len(x) > 1 and x[0] == x[-1] == '"':
        try:
            x = json.loads(x)
        except ValueError:
            pass
    return {"true": 1, "false": 0}.get(x.lower(), x) if len(x) < 6 else x


def _moment(x):
    """(seconds, notation) if this can be a point in time."""
    if isinstance(x, str) and NUMBER.fullmatch(x):
        x = float(x)
    if isinstance(x, (int, float)):
        return next(((x / n, n) for n, top in ((1, 1e11), (1e3, 1e14), (1e6, 1e17)) if abs(x) < top), None)
    if not isinstance(x, str) or not 10 <= len(x) <= 40 or not x[0].isdigit():
        return None
    try:
        t = datetime.fromisoformat(x)
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp(), "text"


def _same(a, b) -> bool:
    """The same value, perhaps in a new notation?"""
    if a == b:
        return True
    if isinstance(a, str) != isinstance(b, str):
        x, y = ((float(v) if "." in v else int(v)) if isinstance(v, str) and NUMBER.fullmatch(v) else v for v in (a, b))
        if x == y:
            return True
    x, y = _moment(a), _moment(b)
    return bool(x and y and (x[1] != y[1] or x[1] == "text") and abs(x[0] - y[0]) < 1)


def _value_lost(old, new, name="", row="") -> int:
    """Is information gone? Filled in, written differently, or a JSON document that gained fields: no."""
    a, b = _norm(old), _norm(new)
    if a in EMPTY:
        return int(_closing(name) and b not in (*EMPTY, 0))
    if _same(a, b):
        return 0
    if GROWS.search(name):                                  # a clock or counter that moves on
        x, y = ((_moment(v) or (None,))[0] for v in (a, b))
        if x is not None and y is not None and x < y < time.time() + 86400:
            return 0
    if VERSION.search(name) or VERSION.search(str(row)):
        x, y = (list(map(int, re.findall(r"\d+", str(v)))) for v in (a, b))
        if x and y > x:
            return 0
    if not (isinstance(a, str) and isinstance(b, str) and a[:1] in ("{", "[") and b[:1] in ("{", "[")):
        return 1
    try:
        return int(bool(_json_lost(json.loads(a), json.loads(b))))
    except (ValueError, RecursionError):
        return 1


def _overwritten(a: Path, b: Path) -> str:
    """What a file that is neither a database nor JSON lost. Growing, and edits to parts of a text, are normal."""
    old, new = a.read_bytes(), b.read_bytes()
    if new.startswith(old):
        return ""
    if b"\0" in old[:8192]:
        return "overwritten"
    if a.suffix == ".jsonl":
        was, now = old.splitlines(), new.splitlines()
        return "overwritten" if len(now) < len(was) or any(map(_value_lost, was, now)) else ""
    if old.startswith(new.rstrip()) and len(old.splitlines()) - len(new.splitlines()) > 1:
        return "overwritten"                                # the end is cut off
    env = a.name == ".env" or a.suffix == ".env"
    was, now = ({re.sub(rb"[\"']", b"", x.strip()) if env else x.strip() for x in y.splitlines()} for y in (old, new))
    lines = was - {b""}
    if env:
        return "settings lost" if any(b"=" in x and not x.startswith(b"#") and x not in now for x in lines) else ""
    return "overwritten" if len(lines - now) * 2 > len(lines) else ""


def _moved(rel: Path, old: Path, new: Path, exclude: list[str]) -> Path | None:
    """Where a file that is gone may be now: the one new place with its name, else the one with the most like path."""
    def tail(r):
        return next((i for i, (x, y) in enumerate(zip(r.parts[::-1], rel.parts[::-1])) if x != y), min(len(r.parts), len(rel.parts)))
    places = [r for r in files(new, exclude) if r.name == rel.name and not (old / r).exists()]
    best = [r for r in places if tail(r) == max(map(tail, places))]
    return best[0] if len(best) == 1 else None


def compare(old: Path, new: Path, exclude: list[str], ignore: list[str], guard=("*",),
            use: Use | None = None) -> dict[str, int]:
    """Everything in `old` that is missing or different in `new`, by file."""
    found: dict[str, int] = {}
    for rel in files(old, exclude):
        a, b = old / rel, new / rel
        if use:
            use.file = str(rel)
        if not is_sqlite(a) and not skipped(rel, guard):
            continue
        if not b.exists() and (place := _moved(rel, old, new, exclude)):
            b = new / place
        if not b.exists():
            found[f"{rel}: file gone"] = 1
        elif is_sqlite(a):
            found.update({f"{rel} {k}": n for k, n in compare_db(a, b, ignore, use).items()})
        elif rel.suffix == ".json" and a.stat().st_size < JSON_LIMIT:
            try:
                before = json.loads(a.read_text())
            except ValueError:
                continue
            try:
                after = json.loads(b.read_text())
            except ValueError:
                found[f"{rel}: no longer valid JSON"] = 1
                continue
            now = _paths(after)
            if use and use.learn:
                was = _paths(before)
                for p in was.keys() | now.keys():
                    if was.get(p) != now.get(p):
                        use.excuses(_entry(p), p, None)
            found.update({f"{rel} {p}: {how}": 1 for p, how in _json_lost(before, after).items()
                          if not (use and how == "changed" and use.excuses(_entry(p), p, now[p]))})
        elif a.stat().st_size and not b.stat().st_size:
            found[f"{rel}: emptied"] = 1
        else:
            lost = _overwritten(a, b)
            if lost:
                found[f"{rel}: {lost}"] = 1
    return found


def harm(found: dict[str, int], normal: dict[str, int]) -> dict[str, int]:
    """Only what the version running today does not do by itself when it starts and answers.

    A few rows more are chance. Ten times as many are not the same habit."""
    return {k: n for k, n in found.items() if k not in normal or n > 10 * normal[k] + 10}


def serious(lost: dict[str, int]) -> dict[str, int]:
    """What a running service does not do to its data by ordinary use. Not here: changed values, a refreshed login, an
    entry that left its list."""
    ends = (": lost", ": table gone", ": column gone", ": gone", ": file gone", ": emptied", ": overwritten", ": damaged",
            ": no longer valid JSON", ": went back", ": points nowhere", ": hides every row")
    return {k: n for k, n in lost.items() if k.endswith(ends) or "malformed" in k or "not a database" in k}


def go_back(snapshot: Path, live: Path, failed: Path, exclude: list[str], ignore: list[str]) -> list[str]:
    """Put the snapshot's databases back and carry over the rows written since. Returns what was left out.

    Other files keep their newest content (a refreshed login must survive) unless they are gone, empty,
    overwritten or no longer valid JSON. The rejected data stays in `failed`.
    """
    notes: list[str] = []
    copy_raw(live, failed, exclude)
    for rel in files(snapshot, exclude):
        a, b = snapshot / rel, live / rel
        b.parent.mkdir(parents=True, exist_ok=True)
        if is_sqlite(a):
            tmp = b.with_name(b.name + ".nk-restore")
            backup_db(a, tmp)
            notes += carry_rows(failed / rel, tmp, ignore)
            for s in SIDE:
                Path(str(b) + s).unlink(missing_ok=True)
            os.replace(tmp, b)
        elif not b.exists() or (a.stat().st_size and not b.stat().st_size) or not _json_ok(a, b) \
                or (a.suffix != ".json" and _overwritten(a, b)):
            shutil.copy2(a, b)
    return notes


def _json_ok(a: Path, b: Path) -> bool:
    if a.suffix != ".json" or a.stat().st_size > JSON_LIMIT:
        return True
    try:
        json.loads(a.read_text())
    except ValueError:
        return True
    try:
        old, new = json.loads(a.read_text()), json.loads(b.read_text())
    except ValueError:
        return False
    return not (isinstance(old, dict) and isinstance(new, dict) and set(old) - set(new))


def copy_raw(src: Path, dst: Path, exclude: list[str]) -> None:
    """Byte copy of a stopped service's data, including damaged databases."""
    for rel in files(src, exclude):
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        for s in ("", *SIDE):
            p = Path(str(src / rel) + s)
            if p.exists():
                shutil.copy2(p, str(dst / rel) + s)


def carry_rows(source: Path, target: Path, ignore: list[str]) -> list[str]:
    """Add rows that exist only in `source`. Rows that do not fit are reported, never forced."""
    notes: list[str] = []
    if not source.exists():
        return notes
    try:
        c = sqlite3.connect(target)
        c.execute("pragma foreign_keys=off")
        c.execute("attach ? as src", (str(source),))
        theirs, ours = _tables(c, "src"), _tables(c, "main")
    except sqlite3.Error as e:
        return [f"{source.name}: new rows unreadable ({e})"]
    for t in ours:
        if t not in theirs or any(fnmatch.fnmatch(t, i) for i in ignore) or any(fnmatch.fnmatch(t.lower(), i) for i in LEDGERS):
            continue
        try:
            cols, key = _columns(c, "main", t)
            have, _ = _columns(c, "src", t)
            common = [x for x in cols if x in have]
            if not key or any(k not in common for k in key):
                continue
            on = " and ".join(f"m.{_q(k)} = s.{_q(k)}" for k in key)
            names = ",".join(map(_q, common))
            c.execute(f"insert or ignore into main.{_q(t)} ({names}) select {names} from src.{_q(t)} s "
                      f"where not exists (select 1 from main.{_q(t)} m where {on})")
            c.commit()
        except sqlite3.Error as e:
            c.rollback()
            notes.append(f"{source.name}/{t}: new rows not carried back ({e})")
    c.close()
    return notes
