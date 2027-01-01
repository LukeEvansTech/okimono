"""A listing whose photo cannot be fetched: the model is never asked about it, so it is held for
the next sweep and the sweep does not say that the model failed. Every name here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import pytest
from fastapi.testclient import TestClient
from fieldkit import collect
from okimono import sweep
from okimono.web import create_app
from test_app import env, subjects  # noqa: F401  # pylint: disable=unused-import

HELD = "The photo could not be fetched for 1 new listing(s)"
SILENT = "The model did not answer for 1 new listing(s)"


def pictured(key, name=None):
    """``env`` fetches no photo, so one with an address is one that could not be fetched."""
    link = f"https://shop.example/{key}"
    return collect.Item(key, name or f"Item {key}", link, "£10.00", image=f"{link}.jpg")


def last(db):
    return db.one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")


@pytest.fixture
def watched(env):  # noqa: F811
    s, db, state = env
    sweep.run(db, s)
    return s, db, state


def test_a_photo_that_cannot_be_fetched_holds_its_listing_and_fails_no_sweep(watched):
    s, db, state = watched
    state["shop"].append(pictured("3"))
    for _ in range(2):  # it stays new, so each sweep tries it again
        sweep.run(db, s)
        assert (last(db)["status"], last(db)["alerts"]) == ("success", "nothing new")
        page = TestClient(create_app(s, db)).get("/runs").text
        assert HELD in page and SILENT not in page
    assert state["asked"] == [] and state["sent"] == []
    assert not db.one("SELECT 1 FROM seen WHERE key = '3'")
    assert db.one("SELECT judged FROM listings WHERE key = '3'")["judged"] is None


def test_it_is_judged_and_mailed_once_the_photo_comes(watched, monkeypatch):
    s, db, state = watched
    state["shop"].append(pictured("3"))
    sweep.run(db, s)
    monkeypatch.setattr(sweep, "photo", lambda *_: "a.jpg")
    s.img_dir.mkdir(exist_ok=True)
    (s.img_dir / "a.jpg").write_bytes(b"made up")
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]


def test_a_model_that_did_not_answer_is_still_a_failure(watched):
    s, db, state = watched
    state["shop"] += [pictured("3"), "4"]
    state["model"] = {"Item 4": None}
    sweep.run(db, s)
    assert last(db)["alerts"] == "failed: the model did not answer"
    page = TestClient(create_app(s, db)).get("/runs").text
    assert HELD in page and SILENT in page


def test_a_renamed_listing_with_no_photo_fails_no_sweep(watched):
    s, db, state = watched
    state["shop"].append("3")
    sweep.run(db, s)
    state["shop"][-1] = pictured("3", "Item 3 renamed")
    sweep.run(db, s)
    assert state["asked"] == ["Item 3"]
    assert last(db)["alerts"] == "nothing new"
    row = db.one("SELECT judged, name FROM listings WHERE key = '3'")
    assert row["judged"] is None and row["name"] == "Item 3 renamed"
