"""The phone reports what it showed on New in one batch. Every name here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import re
from contextlib import contextmanager

import pytest
import test_phone
from fieldkit.db import DB
from okimono import views

made = test_phone.made
BEFORE = "2026-01-01 07:00:00"


@pytest.fixture
def updates(monkeypatch):
    """The statements that marked listings seen."""
    ran, tx = [], DB.tx

    def note(sql):
        if re.match(r"UPDATE listings SET seen", sql):
            ran.append(sql)

    @contextmanager
    def traced(self):
        with tx(self) as c:
            c.set_trace_callback(note)
            yield c

    monkeypatch.setattr(DB, "tx", traced)
    return ran


def seen(db):
    return {r["id"]: r["seen"] for r in db.all("SELECT id, seen FROM listings")}


def test_a_batch_marks_whole_statues_in_one_update(made, updates):
    client, db, _ = made
    for i, more in {
        1: {},
        2: {"twin_of": 1},
        3: {"twin_of": 1, "dropped": 1},  # hidden: marked with its statue
        4: {},
        5: {"twin_of": 4},
        6: {"seen": BEFORE},
        7: {"twin_of": 6},
        8: {},  # not reported, nor is its twin
        9: {"twin_of": 8},
    }.items():
        test_phone.listing(db, i, f"Shop {i}", f"Piece {i}", 3, **more)
    # a head, a hidden twin, both of one statue, one seen before, a repeat and an unknown id
    r = client.post("/api/v1/new/seen", json={"ids": [1, 3, 5, 6, 6, 999]})
    assert r.status_code == 200 and r.json() == client.get("/api/v1/new").json()
    marks = seen(db)
    assert marks[6] == BEFORE and marks[8] is None and marks[9] is None
    new = {marks[i] for i in (1, 2, 3, 4, 5, 7)}
    assert len(new) == 1 and not new & {None, BEFORE}  # one time for the batch
    assert len(updates) == 1


def test_a_full_batch_takes_one_update_and_an_empty_one_marks_nothing(made, updates):
    client, db, _ = made
    test_phone.listing(db, 1, "Shop", "Piece", 3)
    assert client.post("/api/v1/new/seen", json={"ids": []}).status_code == 200
    assert seen(db) == {1: None}
    updates.clear()
    ids = list(range(1, views.NEW_LIMIT + 1))
    assert client.post("/api/v1/new/seen", json={"ids": ids}).status_code == 200
    assert seen(db)[1] and len(updates) == 1
