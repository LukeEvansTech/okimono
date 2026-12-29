"""What an accepted mail marks: all of its listings and the mail itself, or nothing. The shops
and the mail are stubbed, and every name here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import sqlite3

import pytest
import test_app
from fieldkit.db import DB
from okimono import sweep

env = test_app.env
MAILED_BEFORE = "2026-01-02 07:00:00"


@pytest.fixture
def ready(env):
    """``ready(n)``: a mail of ``n`` listings from three shops, one of them (Shop 2) without a
    baseline, the first listing mailed before."""
    s, db, _ = env

    def make(n):
        for table in ("listings", "seen", "seen_sources"):
            db.run(f"DELETE FROM {table}")
        for shop in (0, 1):
            sweep.seen.commit(db, f"Shop {shop}", [])
        for i in range(n):
            db.run(
                "INSERT INTO listings (id, source, key, name, url, first_seen, last_seen, liked,"
                " judged, mailed) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                i + 1,
                f"Shop {i % 3}",
                f"k{i}",
                f"Piece {i}",
                f"https://shop.example/{i}",
                *[MAILED_BEFORE] * 3,
                None if i else MAILED_BEFORE,
            )
        rows = [dict(r) for r in db.all("SELECT * FROM listings ORDER BY id")]
        return {"picks": [], "rest": rows}

    return s, db, make


def marked(db):
    return {r["key"] for r in db.all("SELECT key FROM seen")}


def mailed(db):
    return {r["id"]: r["mailed"] for r in db.all("SELECT id, mailed FROM listings")}


def test_an_accepted_mail_marks_every_listing_it_carried(ready):
    s, db, make = ready
    assert sweep.deliver(db, s, make(60), True) == "sent"
    assert marked(db) == {f"k{i}" for i in range(60) if i % 3 != 2}
    assert not sweep.seen.baselined(db, "Shop 2")  # its baseline is still to come
    dates = mailed(db)
    assert dates.pop(1) == MAILED_BEFORE
    assert None not in dates.values() and MAILED_BEFORE not in dates.values()
    last = db.get(sweep.LAST_MAIL, {})
    assert last["sent"] is True and last["ids"] == list(range(1, 61))


@pytest.mark.parametrize("table", ["listings", "seen"])
def test_marks_cut_short_leave_nothing_marked(ready, table):
    s, db, make = ready
    mail = make(12)
    before = mailed(db)
    at = "INSERT ON seen WHEN NEW.key = 'k7'"
    if table == "listings":
        at = "UPDATE OF mailed ON listings WHEN NEW.id = 8"
    db.run(f"CREATE TRIGGER stopped BEFORE {at} BEGIN SELECT RAISE(ABORT, 'stopped'); END")
    with pytest.raises(sqlite3.IntegrityError):
        sweep.deliver(db, s, mail, True)
    assert not marked(db) and mailed(db) == before
    assert db.get(sweep.LAST_MAIL, {})["sent"] is False
    db.run("DROP TRIGGER stopped")
    assert sweep.deliver(db, s, mail, True) == "sent"
    assert len(marked(db)) == 8 and None not in mailed(db).values()


def test_marking_takes_as_many_transactions_for_a_large_mail(ready, monkeypatch):
    s, db, make = ready
    opened, tx = [], DB.tx

    def counted(self):
        opened.append(1)
        return tx(self)

    def send(*_a):
        opened.clear()  # only what follows the send
        return "sent"

    monkeypatch.setattr(sweep.mail, "send", send)
    counts = []
    for n in (3, 60):
        mail = make(n)
        with monkeypatch.context() as m:
            m.setattr(DB, "tx", counted)
            assert sweep.deliver(db, s, mail, True) == "sent"
        counts.append(len(opened))
    assert counts[0] == counts[1]
