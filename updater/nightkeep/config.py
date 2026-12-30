"""Settings, read from one TOML file. Commands run in bash with NK_* variables set."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    name: str
    root: Path                      # this file's folder; relative paths and commands resolve here
    state: Path                     # clones, releases, snapshots, reports
    app: Path                       # symlink that names the running release
    data: Path | None               # live data folder
    upstream_url: str
    upstream_branch: str = "main"
    # commands
    setup: str = "true"             # install dependencies in $NK_RELEASE
    lint: str = ""                  # one finding per line; only findings upstream lacks count
    test: str = ""                  # runs the files in $NK_TESTS
    start: str = ""                 # start the live service
    stop: str = ""                  # stop the live service
    probe: str = ""                 # exit 0 = the live service really does its job
    rehearse_start: str = ""        # run in the foreground: $NK_RELEASE on $NK_DATA at $NK_PORT
    rehearse_probe: str = ""        # like probe, for the rehearsal
    sanitize: str = ""              # make a data copy safe to start (no real accounts, other port)
    # tests
    test_file: str = r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+\.py$|_test\.\w+$|\.(test|spec)\.\w+$"
    test_name: str = r"(?:def|func|fn)\s+([Tt]est\w+)|\b(?:it|test)\(\s*['\"]([^'\"]+)"
    failed_line: str = r"^(?:FAILED|ERROR)\s+(\S+)"
    assert_line: str = r"^\S+:\d+: AssertionError|ERR_ASSERTION|AssertionError \["     # a check failed, not the test itself
    critical_tests: list[str] = field(default_factory=list)
    duty_dir: Path | None = None    # duty/<patch>/… : tests of what each patch is for
    duty_test: str = ""             # runs the files in $NK_TESTS from the duty folder
    # data
    guard_files: list[str] = field(default_factory=lambda: ["*"])   # files other than databases that must survive
    ignore_tables: list[str] = field(default_factory=list)      # "table", or "table.column" for values that may change
    copy_exclude: list[str] = field(default_factory=lambda: ["logs", "cache", "*.lock", "*.sock", "*.pid"])
    copy_link: list[str] = field(default_factory=list)          # downloads nobody changes in place: linked, not copied
    # resolver
    resolver: str = ""              # reads a task on stdin, edits files in the current folder
    resolver_tries: int = 3
    resolver_timeout: int = 1200
    night_usd: float = 3.0          # all resolver calls of one night together
    probe_usd: float = 1.2          # of night_usd, for looking for promises that tonight's upstream breaks unseen, half for one patch; 0 = off
    probe_seconds: int = 600        # all of that together
    # limits
    test_timeout: int = 900
    start_timeout: int = 90
    soak_seconds: int = 10
    rehearse_seconds: int = 600     # how long a finished release has to keep working on the copy before it may go live
    night_seconds: int = 2400
    ask_after_nights: int = 3       # when a change of yours is the problem
    ask_after_waiting: int = 10     # when every newer upstream version is broken by itself: only upstream can fix that
    keep_releases: int = 4
    port: int = 29871               # rehearsals use this one and the 60 above it

    @classmethod
    def load(cls, path: str | os.PathLike) -> "Config":
        path = Path(path).resolve()
        raw = tomllib.loads(path.read_text())
        flat: dict = {}
        for section, values in raw.items():
            if not isinstance(values, dict):
                raise ValueError(f"{path}: put '{section}' in a section")
            flat.update({("upstream_" + k if section == "upstream" else k): v for k, v in values.items()})
        unknown = set(flat) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"{path}: unknown settings {sorted(unknown)}")
        flat.setdefault("name", path.stem)
        flat["root"] = path.parent
        for k in ("state", "app", "data", "duty_dir"):
            if flat.get(k):
                flat[k] = path.parent / os.path.expanduser(flat[k])
        flat.setdefault("data", None)
        url = os.path.expanduser(flat.get("upstream_url", ""))
        if url and "://" not in url and (path.parent / url).is_dir():       # a local clone
            flat["upstream_url"] = str((path.parent / url).resolve())
        return cls(**flat)

    def env(self, **extra) -> dict:
        e = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "VIRTUAL_ENV", "PYTHONPATH"))}
        e.update(NK_HOME=str(Path(__file__).resolve().parent.parent), NK_ROOT=str(self.root), NK_STATE=str(self.state), NK_APP=str(self.app))
        if self.data:
            e["NK_LIVE_DATA"] = str(self.data)
        e.update({k: str(v) for k, v in extra.items()})
        return e
