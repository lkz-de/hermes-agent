# Nightkeep

Keeps a modified open-source project up to date. Every night it takes in the newest upstream version, puts your
changes back on top, tries the result on a copy of your real data, switches over, and goes back by itself if the
new version is not healthy. It is plain Python 3.11+, with no packages to install.

`hermes/` is a finished setup for a customised Hermes Agent, and `examples/uptime-kuma/` one for a Node project. For
any other project you write one settings file.

## One night

1. **Fetch** the newest upstream commit.
2. **Rebuild** your changes on it, one commit per change. On a conflict, a coding agent proposes an edit. It never
   decides whether the edit is good.
3. **Prove it.** The new version starts on a copy of your data and has to do its job there. The tests of your
   changes run, and so do lint checks and the "duty" tests that say what each change is for.
4. **Fall back** to the newest upstream commit that passes, if the newest one does not.
5. **Switch**: stop, copy the data, move one symlink, start, probe.
6. **Undo** if the live service does not answer. Rows written in the meantime are kept.
7. **Report** what was kept, repaired, undone or held. It asks you only after three nights without progress.

## Set it up for a project

Copy `hermes/nightkeep.toml` and change it. Paths are relative to the file. An unknown setting is an error.
`nightkeep/config.py` lists every setting with its default.

| Setting | What it must do |
|---|---|
| `[project] state, app, data` | Nightkeep's own folder; the symlink your service runs from; the live data folder |
| `[upstream] url, branch` | Where new versions come from |
| `[commands] setup` | Install dependencies inside the new version's folder |
| `start`, `stop` | Start and stop the live service |
| `probe` | Exit 0 only if the live service **really does its job**, not merely that it runs |
| `rehearse_start` | Run `$NK_RELEASE` in the foreground on the data copy `$NK_DATA`, at port `$NK_PORT` |
| `rehearse_probe` | Like `probe`, for that rehearsal |
| `sanitize` | Make the data copy safe to start: no real accounts, no real messages sent |
| `lint` | Print one finding per line. Findings that plain upstream has too are ignored |
| `test` | Run the test files named in `$NK_TESTS` |
| `[tests] duty_dir, duty_test` | A folder `duty/<change name>/` of tests, and the command that runs them |
| `[data] guard_files` | Files, besides SQLite databases, whose content must survive |
| `[data] ignore_tables` | Tables, or `table.column`, that change by chance and should not raise an alarm |
| `[resolver] resolver` | Any command that reads a task on stdin and edits the current folder |
| `night_usd` | The most the resolver may spend in one night, $3 unless you change it |

The better `probe` and the duty tests are, the more Nightkeep can notice. A change without any test can break
without a conflict and without anyone noticing.

Then take over the existing install. Your own commits on top of upstream become the changes it keeps:

```bash
python3 -m nightkeep -c nightkeep.toml adopt /path/to/checkout
```

Run one night, by hand first and later from a timer:

```bash
python3 -m nightkeep -c nightkeep.toml run
```

Other commands: `status` shows what runs and what happened to each change, `back` returns to the version before,
and `watch` keeps probing after a switch and goes back if the service stops working.

## Limits

- Data comparison understands SQLite and plain files. Other databases are not compared or snapshotted.
- The project must run from a folder that a symlink can point to, on one machine.
- The service is down for a few seconds during a switch.

## Tests

```bash
python -m pytest -q updater/tests
```

`python updater/demo.py` plays seven nights on a toy project, including a bad update that is undone.
`replay/contestant.py` plugs Nightkeep into the night-by-night replay on Hermes.
