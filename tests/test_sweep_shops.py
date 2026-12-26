"""One shop or one listing the sweep cannot handle does not cost the others: what is recorded,
what is held and what the Runs page says. Every name and number here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import test_app
from fastapi.testclient import TestClient
from fieldkit import collect, runs
from okimono import profile, sweep
from okimono.web import create_app

env = test_app.env  # the shops, the model and the mail stubbed
item, subjects = test_app.item, test_app.subjects
ONE = "Okimono: 1 for you, 0 other new"
UNCHECKED = "The keywords could not be checked on 1 new listing(s)"


def last_run(db, run_id):
    run = db.one("SELECT status, alerts FROM runs WHERE id = ?", run_id)
    return run["status"], run["alerts"]


def refuse_keywords(monkeypatch, refused):
    """The keyword pass raises for the listing of this name, and reads every other."""
    score = profile.score

    def read(name, *rest):
        if name == refused:
            raise ValueError("private text")
        return score(name, *rest)

    monkeypatch.setattr(sweep.profile, "score", read)
    return lambda: monkeypatch.setattr(sweep.profile, "score", score)


def test_a_shop_that_cannot_be_stored_does_not_cost_the_others(env, monkeypatch):
    s, db, state = env
    other = [item("a", "Red Robot")]
    shop = sweep.sources.jobs
    monkeypatch.setattr(sweep.sources, "jobs", lambda: [("Other", lambda: list(other)), *shop()])
    sweep.run(db, s)
    other.append(item("b", "Blue Robot"))
    state["shop"] = ["1", "2", "3"]
    store = sweep.store

    def refuse(into, items):
        if items[0].source == "Other":
            raise ValueError("private text")
        store(into, items)

    monkeypatch.setattr(sweep, "store", refuse)
    run_id = sweep.run(db, s)
    assert runs.coverage(db, run_id) == ["Other: FAILED (ValueError)", "Shop: ok, 3 listings"]
    assert last_run(db, run_id) == ("partial", "sent")
    assert state["asked"] == ["Item 3"] and subjects(state) == [ONE]
    assert db.one("SELECT judged FROM listings WHERE key = '3'")["judged"]
    monkeypatch.setattr(sweep, "store", store)
    sweep.run(db, s)  # nothing of the refused shop was marked seen
    assert state["asked"] == ["Item 3", "Blue Robot"] and subjects(state) == [ONE] * 2


def test_a_shop_whose_new_listings_cannot_be_told_is_recorded_as_failed(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3"]
    fresh = sweep.seen.fresh

    def refuse(*_):
        raise ValueError("private text")

    monkeypatch.setattr(sweep.seen, "fresh", refuse)
    run_id = sweep.run(db, s)
    assert runs.coverage(db, run_id) == ["Shop: FAILED (ValueError)"]
    assert last_run(db, run_id)[0] == "failed" and state["sent"] == []
    monkeypatch.setattr(sweep.seen, "fresh", fresh)
    sweep.run(db, s)
    assert subjects(state) == [ONE]


def test_a_listing_the_keywords_cannot_read_is_held_and_judged_at_the_next_sweep(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3", "4"]
    restore = refuse_keywords(monkeypatch, "Item 3")
    assert last_run(db, sweep.run(db, s)) == ("success", "sent")
    assert state["asked"] == ["Item 4"] and subjects(state) == [ONE]
    client = TestClient(create_app(s, db))
    assert UNCHECKED in client.get("/runs").text
    assert "Item 3" not in client.get("/new").text
    restore()
    sweep.run(db, s)
    assert state["asked"] == ["Item 4", "Item 3"] and subjects(state) == [ONE] * 2
    assert UNCHECKED not in client.get("/runs").text


def test_a_sweep_that_only_held_a_listing_does_not_blame_the_model(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3"]
    refuse_keywords(monkeypatch, "Item 3")
    assert last_run(db, sweep.run(db, s)) == ("success", "nothing new")
    assert state["asked"] == [] and state["sent"] == []


def test_a_renamed_listing_the_keywords_cannot_read_stays_hidden_until_they_can(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", item("3", "Turtle")]
    sweep.run(db, s)
    client = TestClient(create_app(s, db))
    assert "Turtle" in client.get("/new").text
    state["shop"] = ["1", "2", item("3", "Turtle in a new pose")]
    restore = refuse_keywords(monkeypatch, "Turtle in a new pose")
    assert last_run(db, sweep.run(db, s)) == ("success", "nothing new")
    assert "Turtle" not in client.get("/new").text
    restore()
    sweep.run(db, s)
    assert state["asked"] == ["Turtle", "Turtle in a new pose"]
    assert "Turtle in a new pose" in client.get("/new").text


def test_the_runs_page_says_how_many_listings_a_shops_read_left_out(env):
    s, db, state = env
    sweep.run(db, s)
    said = "Shop: 1 listing(s) dropped: malformed."
    client = TestClient(create_app(s, db))
    assert said not in client.get("/runs").text
    state["shop"] = ["1", "2", "3", collect.Item("4", "Item 4", "https://[x")]
    run_id = sweep.run(db, s)
    assert last_run(db, run_id) == ("success", "sent") and subjects(state) == [ONE]
    assert runs.coverage(db, run_id) == ["Shop: ok, 3 listings"]
    assert said in client.get("/runs").text
    state["shop"] = ["1", "2", "3"]
    sweep.run(db, s)
    assert said not in client.get("/runs").text
