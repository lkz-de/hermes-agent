"""lkz/cron-observability-retention-pr-prep: quiet runs of a watchdog never push out the runs that said something."""

import json

import pytest

OLD_REPORTS = [f"2026-01-0{day}_08-00-00.md" for day in (1, 2, 3)]


@pytest.fixture
def watchdog(hermes_home):
    """Create and run a script-only cron job exactly as the scheduler does; returns its output folder."""
    (hermes_home / "scripts").mkdir()
    (hermes_home / "config.yaml").write_text("cron:\n  output_retention: 3\n", encoding="utf-8")

    def run(prints, **job_options):
        from cron.jobs import get_job
        from cron.scheduler import run_one_job
        from tools.cronjob_tools import cronjob

        (hermes_home / "scripts" / "watch.sh").write_text(f"printf '%s' '{prints}'\n", encoding="utf-8")
        made = json.loads(cronjob(action="create", schedule="every 1h", script="watch.sh", no_agent=True,
                                  deliver="local", **job_options))
        assert made.get("success"), made
        folder = hermes_home / "cron" / "output" / made["job_id"]
        folder.mkdir(parents=True)
        for name in OLD_REPORTS:
            (folder / name).write_text("the disk is filling up", encoding="utf-8")
        run_one_job(get_job(made["job_id"]))
        return folder

    return run


def test_a_quiet_run_does_not_evict_a_report(watchdog):
    """If this fails, a watchdog that runs every few minutes with nothing to say deletes the few run
    reports in which it did find something."""
    names = {p.name for p in watchdog("").iterdir()}
    assert len(names) == 4, f"the quiet run left no trace, or something was pruned: {sorted(names)}"
    assert set(OLD_REPORTS) <= names


def test_a_job_can_set_its_own_retention(watchdog):
    """If this fails, `output_retention` on a single cron job is ignored and the job keeps the general number."""
    try:
        folder = watchdog("disk full", output_retention=2)
    except TypeError as exc:
        pytest.fail(f"cron jobs no longer accept output_retention: {exc}")
    names = sorted(p.name for p in folder.iterdir())
    assert len(names) == 2 and OLD_REPORTS[2] in names, names
