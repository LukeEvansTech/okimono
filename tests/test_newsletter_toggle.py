"""Who gets the email: whoever opted in on the Settings page."""

import datetime as dt

from fastapi.testclient import TestClient
from fieldkit import people
from okimono import sweep
from okimono.web import create_app
from test_app import env  # noqa: F401  # pylint: disable=unused-import

ME = {people.ACCOUNT: "me", people.EMAIL: "me@example.test"}
KIT = {people.ACCOUNT: "kit", people.EMAIL: "kit@example.test"}


def test_the_mail_goes_to_whoever_opted_in(env, monkeypatch):  # noqa: F811
    s, db, state = env
    client = TestClient(create_app(s, db), base_url="http://testserver")
    page = client.get("/settings", headers=ME).text
    assert "Opt in to newsletter" in page and "Sent to me@example.test." in page
    assert 'href="/settings"' in client.get("/notifications", headers=ME).text
    assert "You get no emails" in client.get("/settings", headers=KIT).text  # not asked for
    to = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a: to.append(a[3]) or "sent")
    client.put("/api/v1/email", json={"on": True}, headers=KIT)
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3"]
    sweep.run(db, s)
    client.post("/settings/newsletter", headers=ME)  # an unticked box sends nothing
    state["shop"].append("4")
    sweep.run(db, s)
    assert to == ["me@example.test, kit@example.test", "kit@example.test"]
    client.put("/api/v1/email", json={"on": False}, headers=KIT)
    state["shop"].append("5")
    sweep.run(db, s)
    state["today"] = dt.datetime(2026, 1, 12, 7, 0, tzinfo=dt.UTC)  # a Monday with nothing new
    sweep.heartbeat(db, s)
    assert len(to) == 2


def test_the_phone_is_told_when_nobody_wants_the_mail(env, monkeypatch):  # noqa: F811
    s, db, state = env
    client = TestClient(create_app(s, db), base_url="http://testserver")
    sweep.run(db, s)
    client.put("/api/v1/email", json={"on": False}, headers=ME)
    alerts = []
    answers = iter(["failed: push", "sent"])
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **_k: alerts.append(a[1]) or next(answers))
    state["shop"].append("3")
    for _ in range(3):
        sweep.run(db, s)
    # Tried again after a failure: the alert was all there was to send.
    assert alerts == ["New for you: Item 3"] * 2 and state["sent"] == []
    assert state["asked"].count("Item 3") == 2  # then done with, not judged at every sweep
