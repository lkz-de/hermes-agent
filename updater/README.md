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
   If all is well and upstream came near one of your changes, a model tries to write a test that shows a broken promise
   (see "Probing").
4. **Fall back** to the newest upstream commit that passes, if the newest one does not.
5. **Switch**: stop, copy the data, move one symlink, start, probe.
6. **Undo** if the live service does not answer. Rows written in the meantime are kept.
7. **Report** what was kept, repaired, undone or held. It asks you only after three nights in which a change of yours could not be carried along. If every newer
   upstream version is broken by itself, it waits, says so in the report, and asks after ten nights.

## Set it up for a project

Copy `hermes/nightkeep.toml` and change it. Paths are relative to the file. An unknown setting is an error.
`nightkeep/config.py` lists every setting with its default.

| Setting | What it must do |
|---|---|
| `[project] state, app, data` | Nightkeep's own folder; the symlink your service runs from; the live data folder |
| `[upstream] url, branch` | Where new versions come from |
| `[commands] setup` | Install dependencies, and build if needed, inside the new version's folder |
| `start`, `stop` | Start and stop the live service. `start` returns at once; `stop` waits until it has stopped |
| `probe` | Exit 0 only if the live service **really does its job** |
| `rehearse_start` | Run `$NK_RELEASE` in the foreground on the data copy `$NK_DATA`, at port `$NK_PORT`. Give the program `$NK_DATA_AS` as its data folder: on Linux that is the path of the real data, with the copy in its place for this command only |
| `rehearse_probe` | Like `probe`, for that rehearsal |
| `sanitize` | Make the data copy `$NK_DATA` safe to start: no real accounts, no real messages sent |
| `lint` | Print one finding per line as `path:line: text`, with paths relative to the version's folder |
| `test` | Run the test files named in `$NK_TESTS` |
| `[tests] duty_dir, duty_test` | A folder `duty/<change name>/` of tests, and the command that runs the ones in `$NK_TESTS` |
| `failed_line` | How a failed test looks in the output. The default fits pytest: `FAILED path::name` |
| `assert_line` | How a failed check looks, as opposed to a test that crashed. The default fits pytest and Node |
| `critical_tests` | Upstream test files that must stay green. Leave it empty unless you are sure of them |
| `[data] guard_files` | Files, besides SQLite databases, whose content must survive |
| `ignore_tables` | Tables, or `table.column`, that change by chance and should not raise an alarm |
| `copy_exclude` | Files not worth copying: logs, caches, locks |
| `copy_link` | Large downloads that are never changed in place, such as `tools/*`: copies link to them and take no space |
| `[limits] port` | First of about 60 free ports for rehearsals. Stay below 32768 |
| `[limits] rehearse_seconds` | How long a finished release has to keep working on the data copy before it may go live. Default 600 |
| `start_timeout`, `night_seconds` | How long a start and a whole night may take |
| `[resolver] resolver` | Any command that reads a task on stdin and edits the current folder. `$NK_HOME/resolvers/claude.sh` uses Claude Code |
| `night_usd` | The most the resolver may spend in one night, $3 unless you change it. A try that is cut off counts as the most it was allowed to spend |
| `probe_usd`, `probe_seconds` | How much of `night_usd`, and how long, probing may take. Default $1.20, half of it for one change, and 600 seconds. `probe_usd = 0` switches it off |

Commands run in bash. `test`, `lint`, `setup`, `rehearse_start` and `rehearse_probe` run in the new version's folder.
Available everywhere: `$NK_HOME` (this folder), `$NK_ROOT` (your settings file's folder), `$NK_APP`, `$NK_LIVE_DATA` and
`$NK_STATE`. `$NK_TMP` is an empty folder for tests.

Good to know:

- `guard_files` and `copy_exclude` are shell patterns matched against the path inside the data folder and against the
  bare name. `*` also matches `/`. Name what matters (`uploads/*`) rather than `*`, because a guarded file that the
  service removes in normal use, such as a temporary one, counts as lost. Look at the default `copy_exclude`: a folder
  of yours called `cache` or `logs` is not copied.
- A failing probe is repeated until `start_timeout` is over, so it must not mind being run again.
- Plain upstream, without your changes, is rehearsed as well when the new version fails, to see whose fault it is.
- In guarded files, more is fine: a longer log, extra JSON fields, edits to part of a text. Lost is: a file gone or empty,
  a missing JSON field, a changed picture or other binary file, most lines of a text gone, a line gone from a `.env`.
- Your service has to start from `app`. If the folder there is a real one, `adopt` renames it to
  `<app>.before-nightkeep` and puts the symlink in its place.
- The folders in `duty/` carry the names of your changes as `status` shows them.
- When a duty test fails, the change is suspected first, and the resolver may be called.

### What decides whether this works

- **The probe does a user's job from end to end.** Let it write something, read it back, use data that existed before,
  and look at the content of the answer. "The port is open" misses most bad updates. If there is a background job
  that matters, wait until it has really run.
- **The rehearsal checks the same things** and covers what cannot be tried on the live service.
- **Each of your changes has a duty test** that starts from the outside, as a user would see it, and fails on plain
  upstream. Without a test, a change can stop working with no conflict and nobody would notice. Do not test internal
  names: upstream renames them.
- **Keep the environment clean.** Run tests with `env -i`, a fixed PATH and `HOME="$NK_TMP"`, so that nothing touches your
  own files.
- **Keep the rehearsal harmless.** Replace addresses and tokens in the copy, and let nothing reach the internet that
  must not be sent twice. `sanitize` may run twice on one copy and has to give the same result.
- **Check it before you trust it.** After `adopt`, run `check`: it tries the probe and the rehearsal, and it tells you
  whether each change's tests pass with the change and fail without it. Also stop the service once and see `probe` fail.

Then take over the existing install. Your own commits on top of upstream become the changes it keeps:

```bash
python3 -m nightkeep -c nightkeep.toml adopt /path/to/checkout
```

Have a test written for every promise your changes make. This calls the resolver, up to $2 for each change and try:

```bash
python3 -m nightkeep -c nightkeep.toml promises
```

A change that adds something also promises what stays as it was ("every other run keeps the general limit"). Upstream can
break that half without touching yours, and nobody thinks of testing it. So the model goes through each description and
writes one test per promise into `duty/<change name>/`, in a file with `promises` in its name. A file is kept only if it
passes three times in a row on the version you run today. It also names promises that do not hold today. **Read the
tests**: from then on they decide, like those you wrote. At night they run while the finished version is on its long
trial, so they cost hardly any time.

Test the setup itself:

```bash
python3 -m nightkeep -c nightkeep.toml check
```

Run one night, by hand first and later from a timer:

```bash
python3 -m nightkeep -c nightkeep.toml run
```

Commands are run from this folder (`updater/`), or with it on `PYTHONPATH`. `adopt` first runs your
present version on a copy of the data, and stops if that fails, so a mistake in the rehearsal shows up at once. A change is
named by the line `Nightkeep-Patch: <name>` in its commit message, else by its subject; `adopt --names <file>` sets names.

Other commands: `status` shows what runs and what happened to each change, `back` returns to the version before,
and `watch` keeps probing after a switch and goes back if the service stops working.

Some versions start well and stop working later. So a finished release first has to keep working on the data copy for
`rehearse_seconds` (600 by default; raise it if your nights are long). After the switch, `watch` restarts a failing service
once. If it fails again within a day, it goes back one version and does not install the failing one a second time. A fault
that shows only after both of these is found by the next night's run.

### Every night from a timer (systemd)

`/etc/systemd/system/nightkeep.service`, with your own user, paths and settings file:

```ini
[Unit]
Description=Nightkeep: one night
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=20h
StartLimitBurst=6

[Service]
Type=oneshot
Restart=on-failure
RestartPreventExitStatus=2
RestartSec=1h
User=me
WorkingDirectory=/opt/nightkeep/updater
Environment=PATH=/home/me/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 -m nightkeep -c /etc/nightkeep/nightkeep.toml run
ExecStart=/usr/bin/python3 -m nightkeep -c /etc/nightkeep/nightkeep.toml watch --for 3600
```

`/etc/systemd/system/nightkeep.timer`:

```ini
[Unit]
Description=Nightkeep every night

[Timer]
OnCalendar=*-*-* 03:10
Persistent=true

[Install]
WantedBy=timers.target
```

Turn it on:

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now nightkeep.timer
```

- **Let `start` go through systemd too** (`systemctl start yourservice`), and allow this user to do that without a
  password. A service that `start` launches directly belongs to the nightly job, and systemd ends it with the job.
- `PATH` has to find what your commands use, such as `git`, `uv`, `node` and `claude`.
- `run` ends with code 2 when it needs you, so the unit shows as failed; add `OnFailure=` to be told. `watch` is
  skipped then. A night that is held or undone ends with code 0.
- `run` ends with code 75 when the model refused to start (a usage limit, an outage). The unit then tries again an hour
  later, at most six times a night, and `watch` follows once a try ends well. It counts as one night. Needs systemd 244
  or newer.
- `Persistent=true` makes up for a night on which the machine was off.

## Probing

Upstream can merge cleanly, pass every test, and still break what a change of yours is for, for example with a new
command that does the same job without passing the place you patched.

- **When:** after all checks but the long last trial, and only for changes that share rare names or a file with what
  upstream added. That choice needs no model. It needs a resolver and `duty_test`.
- **What counts:** never the model's opinion, only its test. The test shows one promise twice: on the way that exists
  today and on upstream's new way. All of it passes on the running version. On tonight's version only the new way
  fails, twice, at an assertion. Without your change the known way fails too, or the new way passes.
- **Then** the change is repaired as after any failed test. The test joins your duty tests (in the release, not in your
  own folder) and runs every night. The repairing model may answer that the promise was never made; then the test is
  put aside in `state/probing/`, the version goes live, and the report says so.
- **If the repair fails**, Nightkeep takes the newest version before the culprit. After three nights the test is put
  aside, the update goes through, and you are told.
- A usage limit, an error or an empty budget has the same effect as no probing.
- What there was no time or money for is looked at on the next night, against the last version that was looked at (as long
  as that is still on the disk, see `keep_releases`).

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
