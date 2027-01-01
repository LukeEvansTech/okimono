"""The Reports page: each section's figures on a small invented collection and watch, and its
empty words. ``tests/fixtures/phone/reports.json`` is the phone's exact answer to the same data.
Every name, shop and price here is made up."""

import datetime as dt
import functools
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from okimono import collection, config, reports, votes
from okimono.db import open_db
from okimono.web import create_app

FIXTURE = Path(__file__).parent / "fixtures" / "phone" / "reports.json"
NOW = dt.datetime(2026, 3, 18, 12, tzinfo=dt.timezone.utc)  # a Wednesday
EC, SF, MM = "Example Collectibles", "Sample Figures", "Made-up Market"
WORKS, STUDIO = "Example Works", "Invented Studio"
SKY, MOON = "Sky Pirates", "Moon Knights"
COVERED = "the ones with a price paid and a date bought."


def piece(pid, state, date="", paid=None, maker="", vendor="", franchise=""):
    more = {"maker": maker, "vendor": vendor, "franchise": franchise, "gbp_paid": paid}
    return {"id": pid, "item": f"Example piece {pid}", "state": state, "date": date} | more


# Eight pieces kept (six on the shelf, two on order) and two orders that fell through.
PIECES = [
    piece("P01", "received", "2024-05-02", 320, WORKS, EC, SKY),
    piece("P02", "received", "2024-11-20", 150, WORKS, SF, SKY),
    piece("P03", "received", "2025-02-10", 90, STUDIO, SF, MOON),
    piece("P04", "received", "2025-06-01", None, STUDIO, EC),  # no price, no franchise
    piece("P05", "received", "2025-09-09", 1700, WORKS, EC, SKY),
    piece("P06", "chase: not shipped", "2026-01-15", 200, "", MM, MOON),  # a deposit
    piece("P07", "assumed received (pre-tracking)", "", 400, STUDIO),  # no date, no seller
    piece("P08", "cancelled", "2025-03-03", 500, WORKS, EC, SKY),
    piece("P09", "refunded", "2024-01-01", 250, STUDIO, SF, MOON),
    piece("P10", "waitlist", "2023-07", None, WORKS, EC, SKY),  # a month, and no price
]


def listing(db, lid, source, first, liked: int | None = 0, **more):
    row = {"id": lid, "source": source, "key": f"k{lid}", "name": f"Example statue {lid}"}
    row |= {"url": f"https://shop.example/{lid}", "first_seen": first, "liked": liked}
    row |= {"last_seen": "2026-03-18 07:00:00", "judged": "2026-03-18 07:00:00"} | more
    db.run(
        f"INSERT INTO listings ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        *row.values(),
    )


def seed(db):
    """Two shops first read a week apart, and a third not read to the end yet."""
    collection.replace(db, PIECES)
    db.run(
        "INSERT INTO seen_sources (source, baselined) VALUES (?, ?), (?, ?)",
        *(EC, "2026-02-17 08:00:00", SF, "2026-02-24 08:00:00"),
    )
    listing(db, 1, EC, "2026-02-17 08:00:00", 3)  # the first read: listed before the watch
    listing(db, 2, EC, "2026-02-17 08:00:00", dropped=1)
    listing(db, 3, EC, "2026-02-18 07:00:00", 1)  # the week the watch began: a part week
    listing(db, 4, EC, "2026-02-25 07:00:00", 2)
    listing(db, 5, EC, "2026-03-03 07:00:00", dropped=1)  # hidden, and still a listing
    listing(db, 6, EC, "2026-03-04 07:00:00", 2)
    listing(db, 7, EC, "2026-03-10 07:00:00", None, judged=None)  # no verdict yet
    listing(db, 8, EC, "2026-03-17 07:00:00", 3)  # the week in progress
    listing(db, 9, SF, "2026-02-24 08:00:00", 2)  # a shop added later: its first read
    listing(db, 10, SF, "2026-03-05 07:00:00", twin_of=4)  # the statue listing 4 is: a pick
    listing(db, 11, SF, "2026-03-11 07:00:00", 1)
    listing(db, 12, SF, "2026-03-12 07:00:00")
    listing(db, 13, MM, "2026-03-06 07:00:00")  # its first read is not over: no week has it
    votes.put(db, 4, "good")  # the statue's rating, so both its shops count it
    votes.put(db, 6, "bad")
    votes.put(db, 11, "bad", ["price"])
    votes.put(db, 5, "bad")  # hidden since: its rating is shown nowhere
    votes.put(db, 1, "good")
    votes.clear(db, 1)


@pytest.fixture
def blank(tmp_path, monkeypatch):
    monkeypatch.setenv("OKIMONO_DATA", str(tmp_path))
    s = config.load()
    return s, open_db(s.common.db_path)


@pytest.fixture
def seeded(blank):
    seed(blank[1])
    return blank


def sections(db):
    with db.tx() as con:
        return reports.build(con, now=NOW)


def section(db, title):
    return next(s for s in sections(db) if s["title"] == title)


def worded(one):
    return [(r["label"], r["value"], r["text"]) for r in one["rows"]]


def drawn(one):
    """What a section has to draw, whatever its kind."""
    if one["kind"] == "trend":
        return [p for panel in one["panels"] for p in panel["points"]]
    return one["items"] if one["kind"] == "stats" else one["rows"]


def test_the_tiles_count_what_is_kept(seeded):
    assert section(seeded[1], "Collection")["items"] == [
        {"label": "Paid", "value": "£2,860", "note": "6 of 8 pieces have a price"},
        {"label": "Typical piece", "value": "£320", "note": "median of 5 on the shelf"},
        {"label": "Dearest piece", "value": "£1,700", "note": "on the shelf"},
        {"label": "Cancelled or refunded", "value": "2", "note": "of 10 orders"},
    ]


def test_spend_by_year_says_which_pieces_have_no_price(seeded):
    one = section(seeded[1], "Spend by year")
    assert worded(one) == [
        ("2023", 0, "No price · 1 piece"),
        ("2024", 470, "£470 · 2 pieces"),
        ("2025", 1790, "£1,790 · 2 of 3 pieces"),  # the cancelled order is not in it
        ("2026", 200, "£200 · 1 piece"),
    ]
    assert one["note"].endswith("Covers 5 of 8 pieces: " + COVERED)


def test_a_year_and_the_tile_add_the_same_prices_to_the_same_pound(blank):
    _, db = blank
    paid = [175.90, 75.90, 75.90, 160.80]  # £488.50, which two ways of adding round apart
    collection.replace(
        db, [piece(f"P{n}", "received", "2025-04-01", p) for n, p in enumerate(paid)]
    )
    tile = section(db, "Collection")["items"][0]["value"]
    assert section(db, "Spend by year")["rows"][0]["text"] == f"{tile} · 4 pieces"


def test_a_year_is_the_one_the_collection_shows(blank):
    _, db = blank
    collection.replace(db, [piece("P1", "received", "2026-01-01T00:30:00+01:00", 100)])
    with db.tx() as con:
        (row,) = reports.build(con, tz="Europe/London", now=NOW)[1]["rows"]
    assert row["label"] == "2025"  # half past eleven the night before, in London


@pytest.mark.parametrize("date", ["9999-12-31T23:59:59-05:00", "0000-00-00", "45292", "2023-13"])
def test_a_date_that_is_no_date_is_in_no_year(blank, date):
    _, db = blank
    collection.replace(db, [piece("P1", "received", date, 100)])
    with db.tx() as con:
        one = reports.build(con, tz="Europe/London", now=NOW)[1]
    assert one["rows"] == [] and one["note"].endswith("Covers 0 of 1 pieces: " + COVERED)


def test_spend_by_franchise_seller_and_maker(seeded):
    _, db = seeded
    one = section(db, "Spend by franchise")
    assert worded(one) == [
        (SKY, 2170, "£2,170 · 3 of 4 pieces"),
        (MOON, 290, "£290 · 2 pieces"),
    ]
    assert one["note"] == "Covers 5 of 8 pieces: the ones with a franchise set and a price paid."
    assert worded(section(db, "Spend by seller")) == [
        (EC, 2020, "£2,020 · 2 of 4 pieces"),
        (SF, 240, "£240 · 2 pieces"),
        (MM, 200, "£200 · 1 piece"),
    ]
    assert worded(section(db, "Spend by maker")) == [
        (WORKS, 2170, "£2,170 · 3 of 4 pieces"),
        (STUDIO, 490, "£490 · 2 of 3 pieces"),
    ]


def test_a_long_ranking_is_cut_and_says_so(seeded, monkeypatch):
    monkeypatch.setattr(reports, "TOP", 2)
    one = section(seeded[1], "Spend by seller")
    assert [r["label"] for r in one["rows"]] == [EC, SF]
    assert one["note"] == (
        "The 2 sellers with the most paid, of 3. They cover 4 of 8 pieces: the ones with a"
        " price paid."
    )


def test_prices_on_the_shelf_fall_in_their_bands(seeded):
    one = section(seeded[1], "Price per piece")
    assert worded(one) == [
        ("Under £100", 1, "1 piece"),
        ("£100 to £200", 1, "1 piece"),
        ("£200 to £400", 1, "1 piece"),  # the £200 deposit on an order is not a price
        ("£400 to £800", 1, "1 piece"),
        ("£800 to £1,600", 0, "0 pieces"),
        ("£1,600 or more", 1, "1 piece"),
    ]
    assert one["note"].startswith("Covers 5 of 6 pieces on the shelf")


def test_each_shop_counts_its_listings_picks_and_ratings(seeded):
    one = section(seeded[1], "Shop hit rate")
    assert one["head"] == ["Shop", "Listings", "Picks", "Good", "Bad"]
    assert one["rows"] == [
        [EC, "8", "4 · 50%", "1", "1"],
        [
            SF,
            "4",
            "2 · 50%",
            "1",
            "1",
        ],  # one is a pick, and good, as the other shop's listing of it
        [MM, "1", "0 · 0%", "0", "0"],
    ]
    # three statues rated: the good one is in two rows, and a cleared or hidden rating in none
    assert one["note"].endswith("the statues rated: 1 good and 2 bad in all.")


def test_new_listings_are_counted_in_whole_weeks_without_a_first_read(seeded):
    one = section(seeded[1], "New listings each week")
    (panel,) = one["panels"]
    assert [(p["at"], p["value"]) for p in panel["points"]] == [
        ("2026-02-23", 1.0),  # the second shop's first read, that week, is not news
        ("2026-03-02", 3.0),
        ("2026-03-09", 3.0),
    ]
    assert panel["sentence"] == "3 listings in the last whole week, against 3 in the week before."
    assert "one read" not in one["note"]


def test_one_large_read_is_named(seeded, monkeypatch):
    _, db = seeded
    monkeypatch.setattr(reports, "BATCH", 3)
    for lid in (20, 21, 22):
        listing(db, lid, SF, "2026-03-13 19:00:00")
    note = section(db, "New listings each week")["note"]
    assert note.endswith(
        " 3 came in one read of Sample Figures on Fri 13 Mar 2026, which lifts its week."
    )


# A shop's reads by day of March: None for read, else why not; "cut" for a sweep that read it
# and was cut off, which a restart marks over when it began. The last stored the three.
GAP = " on Fri 13 Mar 2026, after 2 sweeps that could not read it: what the shop listed"


@pytest.mark.parametrize(
    "reads, said",
    [
        ([(9, None), (10, "Timeout"), (11, "Timeout"), (13, None)], GAP),
        ([(9, None), (10, "Timeout"), (11, "Timeout"), (13, "cut")], GAP),
        # read in between by a sweep cut off later: the gap ended there, with its listings
        ([(10, "Timeout"), (11, "Timeout"), (12, "cut"), (13, None)], ", which lifts its week."),
        # the three came outside any sweep, after the last one failed
        ([(9, None), (11, "Timeout"), (12, "Timeout")], GAP),
    ],
)
def test_a_large_read_after_failed_ones_says_how_many(seeded, monkeypatch, reads, said):
    _, db = seeded
    monkeypatch.setattr(reports, "BATCH", 3)
    for lid in (20, 21, 22):
        listing(db, lid, SF, "2026-03-13 07:00:20")
    for run, (day, error) in enumerate(reads, 1):
        at = f"2026-03-{day:02} 07:0"
        over, status = (f"{at}0:00", "interrupted") if error == "cut" else (f"{at}1:00", "partial")
        db.run(
            "INSERT INTO runs (id, started, finished, status) VALUES (?, ?, ?, ?)",
            *(run, f"{at}0:00", over, status),
        )
        error = None if error == "cut" else error
        db.run("INSERT INTO run_sources (run_id, name, error) VALUES (?, ?, ?)", run, SF, error)
        db.run("INSERT INTO run_sources (run_id, name, error) VALUES (?, ?, 'Timeout')", run, EC)
    assert said in section(db, "New listings each week")["note"]


def test_a_large_read_of_a_week_drawn_is_named_before_a_larger_one_this_week(seeded, monkeypatch):
    _, db = seeded
    monkeypatch.setattr(reports, "BATCH", 3)
    for lid in (20, 21, 22):
        listing(db, lid, SF, "2026-03-13 19:00:00")
    for lid in (30, 31, 32, 33):
        listing(db, lid, EC, "2026-03-17 19:00:00")  # the week in progress
    assert " 3 came in one read of Sample Figures" in section(db, "New listings each week")["note"]


def test_a_large_read_before_the_first_week_drawn_is_not_named(seeded, monkeypatch):
    _, db = seeded
    monkeypatch.setattr(reports, "BATCH", 3)
    for lid in (20, 21, 22):
        listing(db, lid, EC, "2026-02-20 19:00:00")  # the part week the watch began
    assert "one read" not in section(db, "New listings each week")["note"]


def test_weeks_count_from_the_first_read_not_the_first_new_listing(blank):
    _, db = blank
    db.run("INSERT INTO seen_sources (source, baselined) VALUES (?, ?)", EC, "2026-03-01 08:00:00")
    listing(db, 1, EC, "2026-03-01 08:00:00")  # the first read, on a Sunday
    listing(db, 2, EC, "2026-03-10 07:00:00")
    (panel,) = section(db, "New listings each week")["panels"]
    assert [(p["at"], p["value"]) for p in panel["points"]] == [
        ("2026-03-02", 0.0),  # a whole week of watching that had nothing new
        ("2026-03-09", 1.0),
    ]


def test_nothing_loaded_says_so_in_every_section(blank):
    s, db = blank
    every = sections(db)
    assert [drawn(one) for one in every] == [[]] * 8
    page = TestClient(create_app(s, db)).get("/reports")
    assert page.status_code == 200
    for one in every:
        assert one["empty"] != "Nothing to show yet." and one["empty"] in page.text


def test_the_page_has_its_tab_and_the_phone_is_sent_the_same_sections(seeded, monkeypatch):
    s, db = seeded
    monkeypatch.setattr(reports, "build", functools.partial(reports.build, now=NOW))
    c = TestClient(create_app(s, db))
    page = c.get("/reports")
    assert page.status_code == 200
    assert page.text.index('href="/profile"') < page.text.index('href="/reports"')
    assert page.text.index('href="/reports"') < page.text.index('href="/runs"')
    marked = page.text[page.text.index('aria-current="page"') - 80 :][:200]
    assert "/reports" in marked
    assert "£2,170 · 3 of 4 pieces" in page.text and "4 · 50%" in page.text
    sent = c.get("/api/v1/reports").json()
    assert dt.datetime.fromisoformat(sent.pop("generated"))
    assert sent == {"sections": sections(db)}
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert sent["sections"] == fixture["sections"]
