"""A scheduled sweep that finds another one going waits for it; one started by hand does not."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import datetime as dt
import threading

import pytest
import test_app
from fastapi.testclient import TestClient
from fieldkit import runs
from okimono import web

env = test_app.env  # the shops, the model and the mail stubbed


@pytest.fixture
def due(env, monkeypatch):
    """The app, its database and the scheduler's job on a thread, with waits a test can sit out."""
    s, db, _ = env
    jobs = []
    far = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)  # the wait is a part of this
    monkeypatch.setattr(runs, "EVERY", 0.02)
    monkeypatch.setattr(runs, "LONGEST", 10.0)
    monkeypatch.setattr(web.scheduler, "next_time", lambda *_: far)
    monkeypatch.setattr(web.scheduler, "missed", lambda *_: False)
    monkeypatch.setattr(
        web.scheduler, "start", lambda expr, tz, job, *_: jobs.append((expr, tz, job))
    )
    client = TestClient(web.create_app(s, db, start_scheduler=True))
    assert len(jobs) == 1
    expr, tz, job = jobs[0]
    assert (expr, tz) == (s.schedule, s.common.timezone)
    return client, db, threading.Thread(target=job, daemon=True)


def ledger(db):
    return [(r["trigger"], r["status"]) for r in db.all("SELECT * FROM runs")]


def test_a_scheduled_sweep_waits_for_the_lock_and_run_now_is_refused_at_once(due):
    client, db, sweep = due
    with runs.only(db) as mine:
        assert mine
        sweep.start()
        sweep.join(0.5)
        assert sweep.is_alive()  # refused, and still waiting
        pressed = client.post("/runs/now", follow_redirects=False)
        assert pressed.headers["location"] == "/runs?run=busy"
        assert not ledger(db)
    sweep.join(10)
    assert not sweep.is_alive()
    assert ledger(db) == [("schedule", "success")]


def test_a_scheduled_sweep_that_waited_too_long_says_so_once(due, monkeypatch):
    _, db, sweep = due
    told = []
    monkeypatch.setattr(runs, "LONGEST", 0.2)
    monkeypatch.setattr("fieldkit.notify.failed", lambda *a, **_k: told.append(a[2]))
    with runs.only(db):
        sweep.start()
        sweep.join(10)
        assert not sweep.is_alive()
    assert len(told) == 1 and told[0].startswith("Another sweep was still running")
    assert not ledger(db)
