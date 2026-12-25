"""The Runs page and its Run now button: the shared page with the mail column and Load data."""

import time

import pytest
from fastapi.testclient import TestClient
from fieldkit import runs, scheduler
from okimono import config, sweep
from okimono.db import open_db
from okimono.web import create_app

OURS = {"origin": "http://testserver", "sec-fetch-site": "same-origin"}


def fake_run(started):
    """A sweep that takes the lock as the real one does and records only its trigger."""

    def run(db, _s, trigger="schedule", **_kw):
        with runs.only(db) as mine:
            if not mine:
                return False
            started.append(trigger)
            return 1

    return run


@pytest.fixture
def made(tmp_path, monkeypatch):
    monkeypatch.setenv("OKIMONO_DATA", str(tmp_path))
    s = config.load()
    db = open_db(s.common.db_path)
    started: list[str] = []
    monkeypatch.setattr(sweep, "run", fake_run(started))
    return TestClient(create_app(s, db)), db, started


def _wait(started):
    for _ in range(50):  # the sweep starts on its own thread
        if started:
            return
        time.sleep(0.02)


def test_runs_shows_each_sweep_with_its_mail_and_sources(made):
    client, db, _ = made
    run_id = runs.start(db, "schedule")
    runs.source(db, run_id, "Example Shop", count=3)
    runs.finish(db, run_id, alerts="failed: relay refused")
    page = client.get("/runs").text
    assert "<th>Mail</th>" in page
    assert '<td data-label="Mail">failed: relay refused</td>' in page
    assert "Example Shop: ok, 3 listings" in page
    assert 'action="/runs/now"' in page and ">Run now</button>" in page
    assert 'action="/import"' in page and "Load data" in page
    assert "in the collection" in page and "Next run" in page
    assert 'href="/runs"' in page and ">Runs<" in page  # the tab


def test_the_old_log_path_moved_to_runs(made):
    client, _, _ = made
    got = client.get("/log?page=2", follow_redirects=False)
    assert (got.status_code, got.headers["location"]) == (301, "/runs?page=2")
    assert client.get("/log", follow_redirects=False).headers["location"] == "/runs"
    assert client.post("/sweep", headers=OURS).status_code in (404, 405)


def test_run_now_starts_one_sweep(made):
    client, _, started = made
    got = client.post("/runs/now", headers=OURS, follow_redirects=False)
    assert (got.status_code, got.headers["location"]) == (303, "/runs?run=started")
    _wait(started)
    assert started == ["manual"]
    assert "Run started." in client.get("/runs?run=started").text


def test_run_now_while_a_sweep_holds_the_lock_starts_nothing(made):
    client, db, started = made
    with runs.only(db):  # the schedule, the phone or a command run by hand
        got = client.post("/runs/now", headers=OURS, follow_redirects=False)
        page = client.get("/runs").text
    assert got.headers["location"] == "/runs?run=busy"
    assert started == []
    # Running is read off the lock, so a sweep in another process shows too.
    assert 'disabled aria-pressed="true">Running</button>' in page


def test_a_press_from_another_site_starts_nothing(made):
    client, _, started = made
    cross = {"origin": "https://elsewhere.example", "sec-fetch-site": "cross-site"}
    assert client.post("/runs/now", headers=cross, follow_redirects=False).status_code == 403
    time.sleep(0.1)
    assert started == []


def test_a_sweep_whose_mail_failed_reads_as_a_failure(made):
    client, db, _ = made
    good = runs.start(db, "schedule")
    runs.source(db, good, "Example Shop", count=3)
    runs.finish(db, good, alerts="sent")
    page = client.get("/runs").text
    assert '<span class="badge ok">Succeeded</span>' in page
    assert '<i class="dot bad">' not in page
    bad = runs.start(db, "schedule")
    runs.source(db, bad, "Example Shop", count=3)
    runs.finish(db, bad, alerts="failed: relay refused")
    page = client.get("/runs").text
    # The same tone as on every other page's status line: the read succeeded, the mail did not.
    assert '<span class="badge bad">Succeeded</span>' in page
    assert '<i class="dot bad">' in page


@pytest.fixture
def restart(tmp_path, monkeypatch):
    """Start the app as ``serve`` does, on a database holding these cut-off sweeps, oldest
    first; answers the triggers of the sweeps the start began."""
    monkeypatch.setenv("OKIMONO_DATA", str(tmp_path))
    s = config.load()
    started: list[str] = []
    monkeypatch.setattr(sweep, "run", fake_run(started))
    monkeypatch.setattr(scheduler, "start", lambda *_a, **_kw: None)  # only the catch-up runs

    def start(*cut_off):
        db = open_db(s.common.db_path)
        for trigger in cut_off:
            runs.start(db, trigger)
        db = open_db(s.common.db_path)  # the restart: what was still running is interrupted
        create_app(s, db, start_scheduler=True)
        return started

    return start


def test_a_start_on_a_fresh_volume_sweeps_at_once(restart):
    started = restart()
    _wait(started)
    assert started == ["start"]


def test_a_cut_off_scheduled_sweep_gets_one_catch_up(restart):
    started = restart("schedule")
    _wait(started)
    assert started == ["start"]


def test_a_cut_off_catch_up_is_left_to_the_schedule(restart):
    started = restart("schedule", "start")
    time.sleep(0.1)
    assert started == []


def test_a_scheduled_sweep_cut_off_after_that_gets_its_own_catch_up(restart):
    started = restart("start", "schedule")
    _wait(started)
    assert started == ["start"]
