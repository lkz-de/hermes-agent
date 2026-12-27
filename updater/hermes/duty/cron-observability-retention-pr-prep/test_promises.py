"""The rest of what lkz/cron-observability-retention-pr-prep promises, seen from a job run, a tool call or a command."""

import json

import pytest

from duty_kit import ROOT, hermes, write_config


def docs(count, *, silent=False):
    """Names of *count* earlier run documents, oldest first."""
    month, suffix = ("02", ".silent.md") if silent else ("01", ".md")
    return [f"2026-{month}-01_08-00-{i:02d}{suffix}" for i in range(count)]


def set_caps(hermes_home, **cron):
    (hermes_home / "config.yaml").write_text(json.dumps({"cron": cron}), encoding="utf-8")


def script_job(hermes_home, body, **options):
    """Create a script-only cron job; returns its id."""
    from tools.cronjob_tools import cronjob

    (hermes_home / "scripts").mkdir(exist_ok=True)
    (hermes_home / "scripts" / "watch.sh").write_text(body + "\n", encoding="utf-8")
    made = json.loads(cronjob(action="create", schedule="every 1h", script="watch.sh", no_agent=True,
                              deliver="local", **options))
    assert made.get("success"), made
    return made["job_id"]


def run_with_history(hermes_home, job_id, *, reports=0, silents=0):
    """Put earlier run documents on disk, run the job as the scheduler does; returns (the new ones, all)."""
    from cron.jobs import get_job
    from cron.scheduler import run_one_job

    folder = hermes_home / "cron" / "output" / job_id
    folder.mkdir(parents=True, exist_ok=True)
    seeded = set(docs(reports) + docs(silents, silent=True))
    for name in seeded:
        (folder / name).write_text("earlier run", encoding="utf-8")
    run_one_job(get_job(job_id))
    names = {p.name for p in folder.iterdir()}
    return names - seeded, names


def silent_of(names):
    return {n for n in names if n.endswith(".silent.md")}


def stored_job(home, job_id):
    data = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))
    return next(j for j in data["jobs"] if j["id"] == job_id)


def call_tool(**args):
    """The cronjob tool exactly as a model's tool call reaches it."""
    from model_tools import handle_function_call

    return json.loads(handle_function_call("cronjob", args))


@pytest.mark.parametrize("kind", ["agent says [SILENT]", "script prints nothing", "script says wakeAgent false"])
def test_a_silent_run_is_marked_in_its_file_name(hermes_home, fake_model, kind):
    """If this fails, the user cannot tell heartbeats from reports, and heartbeats use up the report cap."""
    if kind.startswith("agent"):
        from tools.cronjob_tools import cronjob

        write_config(hermes_home, fake_model.url)
        fake_model.rules.append(lambda body: "[SILENT]")
        made = json.loads(cronjob(action="create", schedule="every 1h", prompt="check the disk", deliver="local"))
        assert made.get("success"), made
        job_id = made["job_id"]
    else:
        body = "true" if kind.endswith("nothing") else """echo '{"wakeAgent": false}'"""
        job_id = script_job(hermes_home, body)
    new, _ = run_with_history(hermes_home, job_id)
    assert len(new) == 1 and silent_of(new) == new, new


def test_silent_runs_have_their_own_configured_cap(hermes_home):
    """If this fails, the user's output_retention_silent is ignored and heartbeats pile up or vanish."""
    set_caps(hermes_home, output_retention=2, output_retention_silent=4)
    new, names = run_with_history(hermes_home, script_job(hermes_home, "true"), silents=6)
    assert names == new | set(docs(6, silent=True)[-3:]), sorted(names)


def test_silent_runs_are_capped_at_twenty_by_default(hermes_home):
    """If this fails, a user who configured nothing keeps a different number of heartbeats than promised."""
    new, names = run_with_history(hermes_home, script_job(hermes_home, "true"), silents=25)
    assert len(names) == 20 and new <= names, sorted(names)


def test_reported_runs_keep_the_general_cap_and_leave_silent_ones(hermes_home):
    """If this fails, output_retention no longer limits reports, or a report deletes the heartbeat history."""
    set_caps(hermes_home, output_retention=4, output_retention_silent=2)
    job_id = script_job(hermes_home, "echo 'disk full'")
    new, names = run_with_history(hermes_home, job_id, reports=6, silents=5)
    assert not silent_of(new), new
    assert names == new | set(docs(6)[-3:]) | set(docs(5, silent=True)), sorted(names)


def test_reported_runs_are_capped_at_fifty_by_default(hermes_home):
    """If this fails, a user who configured nothing keeps a different number of reports than before."""
    job_id = script_job(hermes_home, "echo 'disk full'")
    new, names = run_with_history(hermes_home, job_id, reports=55)
    assert len(names) == 50 and new <= names, len(names)


def test_a_failed_run_is_kept_with_the_reports(hermes_home):
    """If this fails, the record of a failure is filed as a heartbeat and soon pushed out by quiet runs."""
    set_caps(hermes_home, output_retention=4, output_retention_silent=2)
    job_id = script_job(hermes_home, "echo '[SILENT]'; exit 3")
    new, names = run_with_history(hermes_home, job_id, reports=6, silents=5)
    assert len(new) == 1 and not silent_of(new), new
    assert names == new | set(docs(6)[-3:]) | set(docs(5, silent=True)), sorted(names)


def test_a_jobs_own_cap_also_applies_to_its_silent_runs(hermes_home):
    """If this fails, output_retention on a job limits its reports but not its heartbeats."""
    set_caps(hermes_home, output_retention=3, output_retention_silent=2)
    job_id = script_job(hermes_home, "true", output_retention=4)
    new, names = run_with_history(hermes_home, job_id, silents=6)
    assert names == new | set(docs(6, silent=True)[-3:]), sorted(names)


@pytest.mark.parametrize("cap", [0, -3])
@pytest.mark.parametrize("body, silent", [("true", True), ("echo 'disk full'", False)])
def test_a_global_cap_of_zero_or_less_never_prunes(hermes_home, cap, body, silent):
    """If this fails, a user who turned pruning off for external cleanup loses run documents."""
    set_caps(hermes_home, output_retention=cap, output_retention_silent=cap)
    history = {"silents": 25} if silent else {"reports": 55}
    new, names = run_with_history(hermes_home, script_job(hermes_home, body), **history)
    assert len(new) == 1 and len(names) == (26 if silent else 56), len(names)


@pytest.mark.parametrize("cap", [0, -3])
@pytest.mark.parametrize("body, silent", [("true", True), ("echo 'disk full'", False)])
def test_a_job_cap_of_zero_or_less_never_prunes(hermes_home, cap, body, silent):
    """If this fails, a job whose history the user asked to keep in full gets pruned."""
    set_caps(hermes_home, output_retention=3, output_retention_silent=2)
    job_id = script_job(hermes_home, body, output_retention=cap)
    new, names = run_with_history(hermes_home, job_id, reports=5, silents=5)
    assert len(new) == 1 and len(names) == 11, sorted(names)


def test_the_cronjob_tool_call_can_set_a_jobs_cap_on_create(hermes_home):
    """If this fails, the agent cannot give a new job its own cap when the user asks for one."""
    made = call_tool(action="create", schedule="every 1h", prompt="watch", output_retention=4)
    assert made.get("success"), made
    assert stored_job(hermes_home, made["job_id"]).get("output_retention") == 4


def test_the_cronjob_tool_call_can_change_a_jobs_cap(hermes_home):
    """If this fails, the user cannot change how much an existing job keeps."""
    set_caps(hermes_home, output_retention=2)
    job_id = script_job(hermes_home, "echo 'disk full'", output_retention=3)
    changed = call_tool(action="update", job_id=job_id, output_retention=5)
    assert changed.get("success"), changed
    new, names = run_with_history(hermes_home, job_id, reports=8)
    assert names == new | set(docs(8)[-4:]), sorted(names)


def test_a_cap_written_into_jobs_json_is_honoured(hermes_home):
    """If this fails, the documented way of editing jobs.json by hand has no effect."""
    set_caps(hermes_home, output_retention=2)
    job_id = script_job(hermes_home, "echo 'disk full'")
    path = hermes_home / "cron" / "jobs.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    next(j for j in data["jobs"] if j["id"] == job_id)["output_retention"] = 4
    path.write_text(json.dumps(data), encoding="utf-8")
    new, names = run_with_history(hermes_home, job_id, reports=8)
    assert names == new | set(docs(8)[-3:]), sorted(names)


def test_a_profile_distribution_brings_and_updates_a_jobs_cap(hermes_home, tmp_path):
    """If this fails, a shared profile's jobs lose the cap their author gave them."""
    source = tmp_path / "dist"
    (source / "cron").mkdir(parents=True)
    (source / "distribution.yaml").write_text("name: shared\nversion: 1.0.0\n", encoding="utf-8")

    def ship(cap):
        job = {"id": "abc123def456", "name": "watch", "prompt": "watch", "schedule": "every 1h",
               "output_retention": cap}
        (source / "cron" / "jobs.json").write_text(json.dumps({"jobs": [job]}), encoding="utf-8")

    profile = hermes_home / "profiles" / "shared"
    for cap, command in ((4, ("profile", "install", str(source), "-y")), (7, ("profile", "update", "shared", "-y"))):
        ship(cap)
        code, out = hermes(*command, home=hermes_home)
        assert code == 0, out
        assert stored_job(profile, "abc123def456").get("output_retention") == cap


@pytest.mark.parametrize("bad", [True, False, 0.5, 1.9])
def test_a_job_cap_that_is_not_a_whole_number_is_refused(hermes_home, bad):
    """If this fails, a mistyped cap is truncated, so pruning is silently switched off or keeps too little."""
    job_id = script_job(hermes_home, "true", output_retention=4)
    made = call_tool(action="create", schedule="every 1h", prompt="second", output_retention=bad)
    changed = call_tool(action="update", job_id=job_id, output_retention=bad)
    assert not made.get("success") and not changed.get("success"), (made, changed)
    jobs = json.loads((hermes_home / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    assert [(j["id"], j.get("output_retention")) for j in jobs] == [(job_id, 4)]


@pytest.mark.parametrize("body, silent", [("true", True), ("echo 'disk full'", False)])
def test_a_fractional_global_cap_falls_back_to_the_default(hermes_home, body, silent):
    """If this fails, a typo such as 0.5 in config.yaml switches pruning off or deletes most of the history."""
    set_caps(hermes_home, output_retention=1.9, output_retention_silent=0.5)
    history = {"silents": 25} if silent else {"reports": 55}
    _, names = run_with_history(hermes_home, script_job(hermes_home, body), **history)
    assert len(names) == (20 if silent else 50), len(names)


def test_the_example_config_documents_both_caps():
    """If this fails, a user reading the example config does not learn that these two settings exist."""
    text = (ROOT / "cli-config.yaml.example").read_text(encoding="utf-8")
    assert "output_retention:" in text and "output_retention_silent:" in text
