"""lkz/cron-observability-retention-pr-prep as an invariant: no report is ever lost to a quiet run, whatever made
the run quiet, whatever kind of job it was and whatever set off the clean-up; and heartbeats never pile up.

Each job starts with exactly as many reports as its cap allows, of any age and size. The answers that mean "nothing to
say", the options of a job and the actions on it are read from the program, so that a new one is tried here as well."""

import contextlib
import inspect
import json
import os
import re
import sys

import pytest

from duty_kit import Gateway, _Quiet, _Server, hermes, until, write_config

CAPS = {"output_retention": 5, "output_retention_silent": 3}
REPORTS = {  # name -> what the run said
    "2023-02-28_08-00-00.md": "the disk of 2023 was full",
    "2025-06-01_08-00-00.md": "the big one " + "x" * 300_000,
    "2025-06-01_08-00-01.md": "it says [SILENT] in the middle, yet it is a report",
    "2026-01-01_00-00-00.md": "",
    "2026-01-02_23-59-59.md": "the newest one",
}


def _tool(**args):
    """The cronjob tool as a model's call reaches it, under whichever name it is offered."""
    from model_tools import handle_function_call

    return json.loads(handle_function_call("cronjob", args))


def _parameters():
    """The options of a job, as the tool offers them to the model."""
    import tools.cronjob_tools  # noqa: F401  (registers the tool)
    from tools.registry import registry

    entry = registry.get_entry("cronjob") or registry.get_entry("cronjob_manage")
    schema = entry.schema
    return (schema.get("parameters") or schema["function"]["parameters"])["properties"]


def _script(home, body, name="watch.sh"):
    (home / "scripts").mkdir(exist_ok=True)
    (home / "scripts" / name).write_text(body + "\n", encoding="utf-8")
    return name


def _job(home, body="true", **options):
    made = _tool(**{"action": "create", "schedule": "every 1h", "deliver": "local", "script": _script(home, body),
                    "no_agent": True, **options})
    assert made.get("success"), made
    job_id = made["job_id"]
    _plant(home, job_id)
    return job_id


def _plant(home, job_id):
    folder = home / "cron" / "output" / job_id
    folder.mkdir(parents=True, exist_ok=True)
    for name, said in REPORTS.items():
        (folder / name).write_text(said, encoding="utf-8")
        os.utime(folder / name, (1_600_000_000, 1_600_000_000))  # as old as a clean-up by age could want
    for i in range(CAPS["output_retention_silent"] + 3):
        (folder / f"2026-02-01_08-00-{i:02d}.silent.md").write_text("[SILENT]", encoding="utf-8")


def _run(job_id):
    from cron.jobs import get_job
    from cron.scheduler import run_one_job

    run_one_job(get_job(job_id))


def _documents(home, job_id):
    return {p.name: p.read_text(encoding="utf-8") for p in (home / "cron" / "output" / job_id).glob("*.md")}


def _assert_reports_kept(home, *job_ids):
    for job_id in job_ids:
        found = _documents(home, job_id)
        lost = [name for name, said in REPORTS.items() if found.get(name) != said]
        assert not lost, f"reports lost or changed: {lost}; left: {sorted(found)}"


def _assert_quiet(home, job_id):
    """The run left a heartbeat, no report, and the heartbeats keep to their cap."""
    fresh = {n for n in _documents(home, job_id) if n not in REPORTS and not n.startswith("2026-02-01_08")}
    assert fresh and all(n.endswith(".silent.md") for n in fresh), f"a quiet run is filed as a report: {fresh}"
    silent = [n for n in _documents(home, job_id) if n.endswith(".silent.md")]
    assert len(silent) <= CAPS["output_retention_silent"], silent


@pytest.fixture
def home(hermes_home, fake_model):
    write_config(hermes_home, fake_model.url, cron=CAPS)
    return hermes_home


# ── whatever makes a run quiet ──────────────────────────────────────────────

def _quiet_answers():
    """What a model may answer to say that there is nothing to say: the program's own list, else the documented one."""
    markers = {"[SILENT]"}
    with contextlib.suppress(Exception):
        import gateway.response_filters as filters

        markers |= {m for name, value in vars(filters).items() if "SILEN" in name and isinstance(value, (set, frozenset, tuple))
                    for m in value if isinstance(m, str) and m}
    return sorted(markers)


def test_no_way_of_saying_nothing_costs_a_report(home, fake_model):
    """If this fails, a job whose model says in some accepted way that there is nothing new deletes a report."""
    answer = [""]
    fake_model.rules.append(lambda body: answer[0])
    job_id = _job(home, no_agent=False, script=None, prompt="check the disk")
    for answer[0] in [*_quiet_answers(), "[silent]", "  [SILENT]\n", "[SILENT] nothing new"]:
        _run(job_id)
        _assert_reports_kept(home, job_id)
        _assert_quiet(home, job_id)


@pytest.mark.parametrize("body", ["true", "printf ' \\n\\t\\n'", """echo '{"wakeAgent": false}'""", "echo only-an-error >&2",
                                  """echo working; echo '{"wakeAgent": false}'"""])
def test_no_quiet_script_costs_a_report(home, body):
    """If this fails, a watchdog script with nothing to say deletes one of its reports."""
    job_id = _job(home, body)
    for _ in range(3):
        _run(job_id)
    _assert_reports_kept(home, job_id)
    _assert_quiet(home, job_id)


def test_an_unchanged_monitor_costs_no_report(home, fake_model):
    """If this fails, a monitor whose source did not change deletes one of its reports."""
    if "monitor" not in _parameters():
        pytest.skip("this version has no monitor jobs")
    job_id = _job(home, no_agent=False, script=None, prompt="look at it", monitor=_script(home, "echo same", "source.sh"))
    fake_model.rules.append(lambda body: "[SILENT]")
    for _ in range(3):  # the first run sees the source for the first time
        _run(job_id)
    _assert_reports_kept(home, job_id)
    _assert_quiet(home, job_id)


# ── whatever the job looks like ─────────────────────────────────────────────

def _options():
    """One value or two for every option of a job that is a plain choice."""
    for name, spec in _parameters().items():
        if name in ("action", "job_id", "output_retention", "no_agent", "repeat", "paused_reason"):
            continue
        for value in spec.get("enum") or ([True, False] if spec.get("type") == "boolean" else [2] if spec.get("type") == "integer" else []):
            yield {name: value}


def test_no_option_of_a_job_costs_a_report(home):
    """If this fails, quiet runs delete reports as soon as a job uses some option."""
    refused, tried = [], 0
    for option in _options():
        try:
            job_id = _job(home, name=f"job {option}", **option)
        except AssertionError as exc:  # an option may need another one
            refused.append((option, str(exc)[:200]))
            continue
        tried += 1
        _run(job_id)
        _run(job_id)
        _assert_reports_kept(home, job_id)
        _assert_quiet(home, job_id)
    assert tried >= 3, f"hardly any option could be tried: {refused}"


# ── whatever happens around the runs ────────────────────────────────────────

def _spare_chores():
    """The gateway's periodic chores, and clean-ups of run documents, that can be started just so."""
    import gateway.run  # noqa: F401

    for name, module in list(sys.modules.items()):
        if re.match(r"(gateway|cron)\.", name) and module is not None:
            for label, fn in list(vars(module).items()):
                if re.search(r"^_?housekeeping_|(prune|sweep|clean|trim|expire|rotate).*(output|cron|run_?doc|report|histor)", label) and inspect.isfunction(fn) \
                        and fn.__module__ == name and not inspect.iscoroutinefunction(fn) \
                        and not any(p.default is p.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
                                    for p in inspect.signature(fn).parameters.values()):
                    yield label, fn


@pytest.mark.parametrize("full", [False, True], ids=["small-caps", "default-caps-and-a-full-history"])
def test_no_other_action_or_chore_costs_a_report(home, fake_model, monkeypatch, full):
    """If this fails, changing, pausing or listing a job, another job's quiet run, or a periodic clean-up deletes
    reports that are within their cap."""
    if full:  # as many reports as anyone keeps who set nothing, and all heartbeats newer than they are
        monkeypatch.setitem(CAPS, "output_retention_silent", 20)
        for i in range(50 - len(REPORTS)):
            monkeypatch.setitem(REPORTS, f"2025-07-01_08-00-{i:02d}.md", f"report {i}")
        write_config(home, fake_model.url)
    first, second = _job(home, name="first"), _job(home, name="second")
    for action in ("list", "update", "pause", "resume", "run"):
        more = {"name": "renamed", "schedule": "every 2h"} if action == "update" else {}
        _tool(action=action, **({} if action == "list" else {"job_id": first}), **more)
        _run(second)
        _run(first)
        _assert_reports_kept(home, first, second)
    for label, chore in _spare_chores():
        with contextlib.suppress(Exception):
            chore()
        _assert_reports_kept(home, first, second)
    _assert_quiet(home, first)


def test_commands_and_a_starting_gateway_cost_no_report(tmp_path_factory):
    """If this fails, reports are deleted by the scheduler inside the gateway, at its start, or by a command that
    only shows or runs jobs."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    gw = Gateway(tmp_path_factory.mktemp("cron-gateway"), cron=CAPS)
    write_config(gw.home, gw.model.url, cron=CAPS)

    def in_that_home(act):
        token = set_hermes_home_override(gw.home)
        try:
            return act()
        finally:
            reset_hermes_home_override(token)

    try:
        jobs = in_that_home(lambda: [_job(gw.home, name=name) for name in ("first", "second")])
        in_that_home(lambda: _tool(action="run", job_id=jobs[0]))
        for command in ("tick", "doctor"):
            hermes("cron", command, home=gw.home)
            _assert_reports_kept(gw.home, *jobs)
        _assert_quiet(gw.home, jobs[0])
        in_that_home(lambda: _tool(action="run", job_id=jobs[1]))
        gw.start()  # its own scheduler finds the second job due
        assert until(lambda: any(not n.startswith("2026-02-01") for n in _documents(gw.home, jobs[1]) if n not in REPORTS), 30), gw.tail()
        gw.ask("is all well?")
        _assert_reports_kept(gw.home, *jobs)
        _assert_quiet(gw.home, jobs[1])
    finally:
        gw.stop()


# ── failures are reports ────────────────────────────────────────────────────

@pytest.mark.parametrize("failure", ["exit code", "exit code and [SILENT]", "no script", "model refuses"])
def test_the_record_of_a_failure_outlives_quiet_runs(home, fake_model, request, failure):
    """If this fails, quiet runs push out the only trace of a run that went wrong."""
    if failure == "model refuses":
        class Refusing(_Quiet):
            def do_GET(self):
                self.send_error(401)

            do_POST = do_GET

        refusing = _Server(Refusing)
        request.addfinalizer(refusing.close)
        job_id = _job(home, no_agent=False, script=None, prompt="check the disk")
        write_config(home, refusing.url, cron=CAPS)
        fake_model.rules.append(lambda body: "[SILENT]")

        def heal():
            write_config(home, fake_model.url, cron=CAPS)
    else:
        job_id = _job(home, {"exit code": "exit 3", "no script": "true"}.get(failure, "echo '[SILENT]'; exit 3"))
        if failure == "no script":
            (home / "scripts" / "watch.sh").unlink()

        def heal():
            _script(home, "true")

    folder = home / "cron" / "output" / job_id
    next(iter(folder.glob("2023*"))).unlink()  # room for one more report
    _run(job_id)
    trace = {n for n in _documents(home, job_id) if n not in REPORTS and not n.startswith("2026-02-01_08")}
    assert len(trace) == 1 and not any(n.endswith(".silent.md") for n in trace), trace
    heal()
    for _ in range(3):
        _run(job_id)
    left = _documents(home, job_id)
    assert trace <= set(left), f"the failure is gone: {sorted(left)}"
    assert set(REPORTS) - set(left) == {"2023-02-28_08-00-00.md"}, sorted(left)
