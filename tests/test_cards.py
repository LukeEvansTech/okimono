"""The cards of a page read only the statues asked for. Every name here is made up."""

# pylint: disable=protected-access  # the reads are counted on the connection itself
import pytest
from fieldkit.db import DB
from okimono import twins, views
from okimono.db import open_db


@pytest.fixture
def db(tmp_path):
    return open_db(tmp_path / "okimono.db")


def add(db, rows):
    """(id, twin_of, liked, dropped, judged) rows."""
    with db.tx() as c:
        c.executemany(
            "INSERT INTO listings (id, twin_of, liked, dropped, judged, source, key, name, url,"
            " reason, first_seen, last_seen) VALUES (?1, ?2, ?3, ?4, ?5, 'Shop ' || ?1, ?1,"
            " 'Piece ' || ?1, '', 'reason ' || ?1, '2026-01-01 07:00:00', '2026-01-01 07:00:00')",
            rows,
        )


def rows(db, *ids):
    return [dict(db.one("SELECT * FROM listings WHERE id = ?", i)) for i in ids]


def shape(cards):
    return [(c["id"], [m["id"] for m in c["shops"]], c["liked"], c["reason"]) for c in cards]


JUDGED = "2026-01-01 07:00:00"


def test_a_card_is_its_earliest_shown_listing_with_the_best_verdict(db):
    add(
        db,
        [
            (1, None, 1, 1, JUDGED),  # dropped: its statue stays
            (2, 1, 1, 0, JUDGED),
            (3, 1, 3, 0, JUDGED),
            (4, 1, 3, 0, None),  # not judged
            (5, None, 2, 0, JUDGED),  # its only twin is dropped
            (6, 5, 3, 1, JUDGED),
            (7, None, 1, 0, JUDGED),
            (8, None, 1, 0, JUDGED),
            (9, None, 2, 1, JUDGED),  # both of the statue's listings dropped
            (10, 9, 2, 1, JUDGED),
        ],
    )
    asked = rows(db, 7, 3, 5, 2, 8, 10)
    db.run("UPDATE listings SET dropped = 1 WHERE id = 8")  # since the page's rows were read
    want = [(7, [7], 1, "reason 7"), (2, [2, 3], 3, "reason 3"), (5, [5], 2, "reason 5")]
    assert shape(twins.cards(db, asked)) == want
    only = twins.cards(db, asked, lambda m: m["id"] in (3, 7))
    assert shape(only) == [want[0], (3, [3], 3, "reason 3")]
    assert not twins.cards(db, [])


def test_a_page_reads_only_its_own_statues_in_a_few_statements(db, monkeypatch):
    """Neither many other statues nor a fuller page makes more statements or rows."""
    add(db, [(i, None, 1, 0, JUDGED) for i in range(1, views.NEW_LIMIT + 1)])
    add(db, [(1000, 1, 1, 0, JUDGED)])
    one, full = rows(db, 1), rows(db, *range(1, views.NEW_LIMIT + 1))
    asked, connect = {"statements": 0, "rows": 0}, DB._connect

    def counted(self, kept):
        c = connect(self, kept)
        c.set_trace_callback(
            lambda sql: asked.update(statements=asked["statements"] + ("SELECT" in sql))
        )
        make = c.row_factory

        def row(cursor, values):
            asked["rows"] += 1
            return make(cursor, values)

        c.row_factory = row
        return c

    def cost(page):
        asked.update(statements=0, rows=0)
        with monkeypatch.context() as m:
            m.setattr(DB, "_connect", counted)
            fresh = DB(db.path, read_only=True)  # no connection kept from before the count
            cards = twins.cards(fresh, page)
        return shape(cards), dict(asked)

    before = [cost(one), cost(full)]
    assert before[0][0] == [(1, [1, 1000], 1, "reason 1")]
    assert before[0][1]["rows"] <= 3 and before[1][1]["statements"] == before[0][1]["statements"]
    add(db, [(i, None, 1, 0, JUDGED) for i in range(2000, 3000)])
    add(db, [(i + 1000, i, 1, 0, JUDGED) for i in range(2000, 3000)])
    assert [cost(one), cost(full)] == before
