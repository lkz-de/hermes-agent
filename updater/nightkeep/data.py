"""Copies of live data, loss detection, snapshots, and going back without losing new rows."""
from __future__ import annotations

import fnmatch
import json
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

MAGIC = b"SQLite format 3\0"
SIDE = ("-wal", "-shm", "-journal")
JSON_LIMIT = 8_000_000
# Where frameworks note which schema changes they made (knex, Django, Alembic, Rails, Prisma, Flyway, goose, ...).
# These rows belong to the schema, not to the owner: carried into an older schema they would make the next update skip
# a change that is not there.
# An empty field that gets filled in has lost nothing, except where the filling itself says that the row is over.
EMPTY = (None, "", b"", "{}", "[]", "null", '""')
CLOSING = ("*delete*", "*archive*", "*ended*", "*end_reason*", "*expire*", "*revoke*", "*disable*", "*remove*", "*hidden*",
           "*closed*", "*suspend*", "*cancel*", "*superseded*", "*pruned*", "*trash*", "*finished*")
LEDGERS = ("*migration*", "alembic_version*", "*schema_version*", "*schema_history*", "*db_version*", "databasechangelog*")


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


def copy(src: Path, dst: Path, exclude: list[str]) -> None:
    """A consistent copy: databases through SQLite's own backup, so a running service is fine."""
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
        else:
            shutil.copy2(src / rel, dst / rel)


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
            and not any(n.startswith(v + "_") for v in virtual)}


def _columns(c, schema: str, table: str):
    info = c.execute(f"pragma {schema}.table_info({_q(table)})").fetchall()
    return [r[1] for r in info], [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]


def compare_db(old: Path, new: Path, ignore: list[str]) -> dict[str, int]:
    """What the rows of `old` lost on the way to `new`: {'table: lost': n, 'table.column: changed': n}."""
    found: dict[str, int] = {}
    try:
        c = sqlite3.connect(f"file:{new}?mode=ro", uri=True, timeout=30)
        c.text_factory = bytes
        c.execute("attach ? as old", (f"file:{old}?mode=ro",))
        state = c.execute("pragma main.quick_check(1)").fetchone()[0]
        if state not in (b"ok", "ok"):
            return {"database: damaged": 1}
        c.text_factory = str
        c.create_function("nk_lost", 3, _value_lost, deterministic=True)
        before, after = _tables(c, "old"), _tables(c, "main")
        for t, sql in before.items():
            if any(fnmatch.fnmatch(t, i) for i in ignore):
                continue
            rows = c.execute(f"select count(*) from old.{_q(t)}").fetchone()[0]
            if not rows:
                continue
            if t not in after:
                if not _table_moved(c, t, before, after, rows):
                    found[f"{t}: table gone"] = rows
                continue
            if any(fnmatch.fnmatch(t.lower(), i) for i in LEDGERS):
                found.update(_ledger_back(c, t))
                continue
            cols, key = _columns(c, "old", t)
            now, _ = _columns(c, "main", t)
            common = [x for x in cols if x in now]
            if not key and "WITHOUT ROWID" not in sql.upper():
                key = ["rowid"]
            if any(k not in now and k != "rowid" for k in key):
                left = c.execute(f"select count(*) from main.{_q(t)}").fetchone()[0]
                if left < rows:
                    found[f"{t}: lost"] = rows - left
                continue
            on = " and ".join(f"o.{_q(k)} is n.{_q(k)}" for k in key)
            join = f"from old.{_q(t)} o left join main.{_q(t)} n on {on.replace(' is ', ' = ')}"
            lost = c.execute(f"select count(*) {join} where n.{_q(key[0])} is null "
                             f"and o.{_q(key[0])} is not null").fetchone()[0]
            if lost:
                found[f"{t}: lost"] = lost
            rest = [x for x in common if x not in key and not any(fnmatch.fnmatch(f"{t}.{x}", i) for i in ignore)]
            for i in range(0, len(rest), 50):
                part = rest[i:i + 50]
                sums = ",".join(f"coalesce(sum(case when o.{_q(x)} is n.{_q(x)} then 0 "
                                f"else nk_lost(o.{_q(x)}, n.{_q(x)}, {int(_closing(x))}) end),0)" for x in part)
                hit = c.execute(f"select {sums} {join} where n.{_q(key[0])} is not null").fetchone()
                found.update({f"{t}.{x}: changed": n for x, n in zip(part, hit) if n})
            for x in cols:
                if x not in now and c.execute(
                        f"select 1 from old.{_q(t)} where {_q(x)} is not null and {_q(x)} <> '' limit 1").fetchone() \
                        and not any(_column_moved(c, x, y, join, key[0]) for y in now if y not in cols):
                    found[f"{t}.{x}: column gone"] = rows
        c.close()
    except sqlite3.Error as e:
        found[f"database: unreadable ({e})"] = 1
    return found


def _closing(name: str) -> bool:
    return any(fnmatch.fnmatch(name.lower(), i) for i in CLOSING)


def _column_moved(c, x: str, y: str, join: str, key: str) -> bool:
    """Did the values of the dropped column `x` go to the new column `y`, row by row?"""
    return not c.execute(f"select 1 {join} where n.{_q(key)} is not null and o.{_q(x)} is not null and o.{_q(x)} <> '' "
                         f"and o.{_q(x)} is not n.{_q(y)} limit 1").fetchone()


def _table_moved(c, t: str, before: dict, after: dict, rows: int) -> bool:
    """Is there a new table with every column and every row of the dropped one?"""
    cols, _ = _columns(c, "old", t)
    names = ",".join(map(_q, cols))
    return any(set(cols) <= set(_columns(c, "main", n)[0])
               and c.execute(f"select count(*) from main.{_q(n)}").fetchone()[0] >= rows
               and not c.execute(f"select {names} from old.{_q(t)} except select {names} from main.{_q(n)} limit 1").fetchone()
               for n in after if n not in before)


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


def _paths(value, at="") -> dict[str, str]:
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
    return {at: json.dumps(value)}


def _number(x):
    """The number or moment a value stands for, so that a new notation is not taken for a new value."""
    if isinstance(x, (int, float)):
        return float(x)
    if not isinstance(x, str) or not 0 < len(x) <= 40 or not x[0].isdigit() and x[0] not in "+-.":
        return None
    try:
        return float(x)
    except ValueError:
        pass
    try:
        t = datetime.fromisoformat(x)
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def _plain(x: str) -> bool:
    """Digits as text can be a name: 007 is not 7."""
    try:
        return float(x) is not None
    except ValueError:
        return False


def _value_lost(old, new, closing=0) -> int:
    """Is information gone? Filled in, written differently, or a JSON document that gained fields: no."""
    if old in EMPTY:
        return int(bool(closing) and new not in EMPTY)
    a, b = _number(old), _number(new)
    if type(old) is not type(new) or isinstance(old, str) and not (_plain(old) and _plain(new)):
        if a is not None and b is not None and abs(a - b) < 1e-3:
            return 0
    if not (isinstance(old, str) and isinstance(new, str) and old[:1] in ("{", "[") and new[:1] in ("{", "[")):
        return 1
    try:
        a, b = _paths(json.loads(old)), _paths(json.loads(new))
    except (ValueError, RecursionError):
        return 1
    return int(any(_leaf_lost(p, v, b) for p, v in a.items()))


def _leaf_lost(p: str, v: str, after: dict[str, str]) -> bool:
    if after.get(p) == v:
        return False
    if v in EMPTY:
        return _closing(p.rsplit("/", 1)[-1]) and after.get(p) not in (None, *EMPTY)
    return True


def _overwritten(a: Path, b: Path) -> str:
    """What a file that is neither a database nor JSON lost. Growing, and edits to parts of a text, are normal."""
    old, new = a.read_bytes(), b.read_bytes()
    if new.startswith(old):
        return ""
    if b"\0" in old[:8192]:
        return "overwritten"
    now = {x.strip() for x in new.splitlines()}
    lines = {x.strip() for x in old.splitlines() if x.strip()}
    if a.name == ".env" or a.suffix == ".env":
        return "settings lost" if any(b"=" in x and not x.startswith(b"#") and x not in now for x in lines) else ""
    return "overwritten" if len(lines - now) * 2 > len(lines) else ""


def compare(old: Path, new: Path, exclude: list[str], ignore: list[str], guard=("*",)) -> dict[str, int]:
    """Everything in `old` that is missing or different in `new`, by file."""
    found: dict[str, int] = {}
    for rel in files(old, exclude):
        a, b = old / rel, new / rel
        if not is_sqlite(a) and not skipped(rel, guard):
            continue
        if not b.exists():
            found[f"{rel}: file gone"] = 1
        elif is_sqlite(a):
            found.update({f"{rel} {k}": n for k, n in compare_db(a, b, ignore).items()})
        elif rel.suffix == ".json" and a.stat().st_size < JSON_LIMIT:
            try:
                before = _paths(json.loads(a.read_text()))
            except ValueError:
                continue
            try:
                after = _paths(json.loads(b.read_text()))
            except ValueError:
                found[f"{rel}: no longer valid JSON"] = 1
                continue
            for p, v in before.items():
                if _leaf_lost(p, v, after):
                    found[f"{rel} {p}: {'changed' if p in after else 'gone'}"] = 1
        elif a.stat().st_size and not b.stat().st_size:
            found[f"{rel}: emptied"] = 1
        else:
            lost = _overwritten(a, b)
            if lost:
                found[f"{rel}: {lost}"] = 1
    return found


def harm(found: dict[str, int], normal: dict[str, int]) -> dict[str, int]:
    """Only what the version running today does not do by itself when it starts and answers."""
    return {k: n for k, n in found.items() if k not in normal}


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
