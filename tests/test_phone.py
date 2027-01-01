"""The phone's JSON. ``tests/fixtures/phone/*.json`` are the exact answers to invented data; the
phone app decodes copies of the same files. Every name, shop and price here is made up."""

import base64
import datetime as dt
import io
import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from fieldkit import photos, runs, verdict
from okimono import collection, config, judge, phone, profile, sweep, views, votes
from okimono.db import open_db
from okimono.web import create_app
from PIL import Image

FIXTURES = Path(__file__).parent / "fixtures" / "phone"
NEXT = dt.datetime(2026, 1, 3, 7, 0, tzinfo=dt.timezone.utc)
LIKES = {
    "franchises": {"Sky Pirates": 2, "Moon Knights": 1},
    "studios": {"Example Works": 1},
    "aliases": {},
    "characters": {"Sky Pirates": ["Captain Wren", "Gull"], "Moon Knights": []},
    "never": ["Grim Baron"],
    "notes": ["Big bases are fine.", "No busts."],
}
RECORDS = [
    {
        "id": "P001",
        "item": "Captain Wren 1/6 statue",
        "maker": "Example Works",
        "vendor": "Example Collectibles",
        "order_ref": "EC-1001",
        "date": "2025-11-02",
        "gbp_paid": 320,
        "franchise": "Sky Pirates",
        "state": "received",
        "type": "statue",
        "parcels": [{"name": "Box 1", "carrier": "Example Post", "delivered": True}],
    },
    {
        "id": "P002",
        "item": "Gull diorama",
        "maker": "Example Works",
        "vendor": "Sample Figures",
        "date": "2025-12-20",
        "gbp_paid": 145.5,
        "currency": "USD",
        "amount": 185,
        "franchise": "Sky Pirates",
        "state": "chase: no dispatch date",
        "notes": ["Deposit paid in March."],
    },
    {"id": "P003", "item": "Moon Knight bust", "state": "refunded"},
]


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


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
    monkeypatch.setattr(votes, "time", lambda: 1700000000)
    monkeypatch.setattr(phone.scheduler, "next_time", lambda *a: NEXT)
    s = config.load()
    db = open_db(s.common.db_path)
    started = []
    monkeypatch.setattr(sweep, "run", fake_run(started))
    return TestClient(create_app(s, db)), db, started


def listing(db, lid, source, name, liked, **kw):
    detail = {
        "photos": [f"d{lid}a.jpg", f"d{lid}b.jpg"],
        "text": "A resin statue.\n\nLimited to 300 pieces.",
        "facts": {"scale": "1/6", "edition": "300", "material": "Resin"},
        "complete": True,
        "tries": 1,
    }
    row = {
        "id": lid,
        "source": source,
        "key": f"k{lid}",
        "name": name,
        "url": f"https://shop.example/{lid}",
        "price": "£299.00",
        "tags": '["Statue", "Pre-order"]',
        "first_seen": f"2026-01-0{lid % 3 + 1} 07:{lid % 60:02d}:00",
        "last_seen": "2026-01-02 07:00:00",
        "liked": liked,
        "reason": f"{name} matches a character you collect" if liked >= 2 else "",
        "judged": "2026-01-02 07:00:00",
        "photo": f"p{lid}.jpg",
        "detail": json.dumps(detail),
        **kw,
    }
    cols = ", ".join(row)
    db.run(f"INSERT INTO listings ({cols}) VALUES ({', '.join('?' * len(row))})", *row.values())


def seed(db):
    profile.save(db, LIKES)
    collection.replace(db, RECORDS)
    listing(db, 1, "Example Collectibles", "Captain Wren on deck", 3)
    listing(db, 2, "Sample Figures", "Captain Wren on deck statue", 3, twin_of=1, price="")
    db.run("INSERT INTO twin_links (a, b, how, made) VALUES (1, 2, 'model', '2026-01-02 07:00:00')")
    listing(db, 3, "Sample Figures", "Gull with lantern", 2, photo="")
    listing(db, 4, "Example Collectibles", "Robot pilot", 1, url="javascript:alert(1)")
    listing(db, 5, "Example Collectibles", "Hidden one", 0, dropped=1)
    listing(db, 6, "Example Collectibles", "Not judged yet", 0, judged=None)
    listing(db, 7, "Sample Figures", "Gull and Captain Wren duo", 3)
    listing(db, 8, "Example Collectibles", "Captain Wren 1/4 premium", 2, price="£1,150.00")
    listing(db, 9, "Sample Figures", "Gull night version", 2)
    # the last mail held two picks (one of them a statue two shops list) and one other
    db.put(sweep.LAST_MAIL, {"ids": [1, 2, 4, 7], "at": "2026-01-02 07:03:00", "sent": True})
    votes.put(db, 1, "good")
    votes.put(db, 4, "bad", ["price", "character"])
    photos.give(db, "P001", "s1.jpg")
    photos.give(db, "P002", "s2.jpg")
    db.run(
        "INSERT INTO runs (id, started, finished, status, trigger, listings, alerts, error)"
        " VALUES (1, '2026-01-02 07:00:00', '2026-01-02 07:03:10', 'success', 'schedule', 40,"
        " 'sent', NULL)"
    )
    db.run(
        "INSERT INTO run_sources (run_id, name, count, error, seconds, partial)"
        " VALUES (1, 'Example Collectibles', 24, NULL, 3.5, 0),"
        " (1, 'Sample Figures', 16, NULL, 2.25, 0)"
    )


@pytest.mark.parametrize(
    "path, name",
    [
        ("/api/v1/status", "status.json"),
        ("/api/v1/runs", "runs.json"),
        ("/api/v1/new", "new.json"),
        ("/api/v1/new/picks", "new-picks.json"),
        ("/api/v1/new/other", "new-other.json"),
        ("/api/v1/listings/1", "listing.json"),
        ("/api/v1/today", "today.json"),
        ("/api/v1/shelf", "shelf.json"),
        ("/api/v1/collection", "collection.json"),
        ("/api/v1/collection?show=open", "collection-open.json"),
        ("/api/v1/collection/P002", "piece.json"),
        ("/api/v1/orders", "orders.json"),
        ("/api/v1/likes", "likes.json"),
    ],
)
def test_answers_are_the_recorded_ones(made, path, name):
    client, db, _ = made
    seed(db)
    assert client.get(path).json() == fixture(name)


def test_hidden_restores_only_current_page_drops_and_clears_bad_using_the_shown_version(made):
    client, db, _ = made
    seed(db)
    item = sweep.collect.Item(
        "k10",
        "Gull at dawn",
        "https://shop.example/10",
        "",
        "",
        ["Statue", "Pre-order"],
        "Sample Figures",
    )
    listing(
        db,
        10,
        item.source,
        item.name,
        2,
        judged_as=sweep.sig(item),
        dropped=1,
        reason=sweep.PAGE_DROP,
        detail="",
    )
    listing(db, 11, item.source, "Renamed", 2, judged_as="old", dropped=1, reason=sweep.PAGE_DROP)
    listing(db, 12, item.source, "Keyword", 0, dropped=1, reason="hidden by a keyword")
    listing(db, 13, item.source, item.name, 0)
    sweep.record(db, 13, item, (True, 0, sweep.PAGE_DROP))
    db.run("UPDATE listings SET judged = NULL WHERE id = 13")
    assert sweep.record_same(
        db, dict(db.one("SELECT * FROM listings WHERE id = 13")), item, (True, 0, sweep.PAGE_DROP)
    )
    assert not db.one("SELECT reason FROM listings WHERE id = 13")["reason"]
    hidden = client.get("/api/v1/hidden").json()
    assert hidden == fixture("hidden.json")
    for lid in (1, 4, 5, 6, 11, 12, 13, 99):
        assert client.post(f"/api/v1/listings/{lid}/restore").status_code == 409
    assert client.get("/api/v1/listings/10").status_code == 404
    assert client.post("/api/v1/listings/10/restore").json() == {"id": 10}
    assert client.post("/api/v1/listings/10/restore").status_code == 409
    shown = client.get("/api/v1/listings/10").json()
    assert shown["photos"] == ["/img/p10.jpg"] and not shown["reading"] and not shown["vote"]
    assert client.get("/listing/10").status_code == 200
    assert 10 in [r["id"] for r in views.new_cards(db)["picks"]]
    clear = {"rating": "", "version": hidden["items"][1]["vote_version"]}
    assert client.put("/api/v1/listings/4/vote", json=clear).json()["vote"] is None
    assert client.get("/api/v1/hidden").json() == {"items": []}


def test_hidden_has_one_row_per_bad_statue_and_a_changed_rating_is_safe(made):
    client, db, _ = made
    seed(db)
    votes.put(db, 1, "bad")
    votes.put(db, 2, "bad")
    rows = client.get("/api/v1/hidden").json()["items"]
    assert sorted(r["id"] for r in rows) == [1, 4]
    version = next(r["vote_version"] for r in rows if r["id"] == 1)
    votes.change(db, 2, "good", version)
    assert (
        client.put("/api/v1/listings/1/vote", json={"rating": "", "version": version}).status_code
        == 409
    )
    assert client.get("/api/v1/listings/1").json()["vote"]["rating"] == "good"


def test_filters_and_paging_follow_the_pages(made, monkeypatch):
    client, db, _ = made
    seed(db)
    found = client.get("/api/v1/collection", params={"q": "gull", "franchise": "Sky Pirates"})
    assert [i["id"] for i in found.json()["items"]] == ["P002"]
    unset = client.get("/api/v1/collection", params={"franchise": "-"}).json()
    assert [i["id"] for i in unset["items"]] == ["P003"]
    head = client.get("/api/v1/shelf", params={"show": "open"}).json()
    assert (head["pieces"], head["paid"], head["paid_note"]) == (1, "£145.50", "")
    monkeypatch.setattr(phone.api, "PER_PAGE", 2)
    first = client.get("/api/v1/collection").json()
    assert (len(first["items"]), first["pages"], first["total"]) == (2, 2, 3)
    assert [i["id"] for i in client.get("/api/v1/collection?page=2").json()["items"]] == ["P003"]
    assert client.get("/api/v1/collection?page=9").json()["items"] == []
    for path in ("/api/v1/collection?page=0", "/api/v1/new/picks?page=x", "/api/v1/runs?page=-1"):
        bad = client.get(path)
        assert bad.status_code == 400 and bad.json()["error"], path


def test_a_photo_sent_from_the_phone_becomes_the_pieces(made, monkeypatch):
    client, db, _ = made
    seed(db)
    buf = io.BytesIO()
    Image.new("RGB", (40, 50), "red").save(buf, "JPEG")
    sent = {"photo": base64.b64encode(buf.getvalue()).decode()}
    was = client.get("/api/v1/collection/P003").json()
    now = client.post("/api/v1/collection/P003/photo", json=sent).json()
    assert was["photo"] is None and client.get(now["photo"]).status_code == 200
    assert now == client.get("/api/v1/collection/P003").json() == was | {"photo": now["photo"]}
    target = "/api/v1/collection/P003/photo"
    assert client.post("/api/v1/collection/P999/photo", json=sent).status_code == 404
    assert client.post(target, json={"photo": "bm8="}).status_code == 422  # not a picture
    assert client.post(target, json={"photo": "!"}).status_code == 422
    monkeypatch.setattr(collection, "PHOTO_UPLOAD", 10)
    assert client.post(target, json=sent).status_code == 413
    assert client.get("/api/v1/collection/P003").json()["photo"] == now["photo"]


def test_tones_are_the_shared_words(made):
    client, db, _ = made
    seed(db)
    tones = {i["tone"] for i in client.get("/api/v1/collection").json()["items"]}
    tones.add(client.get("/api/v1/collection/P001").json()["tone"])
    assert tones == {"warn", "plain"}


def test_what_is_not_shown_has_no_answer(made):
    client, db, _ = made
    seed(db)
    for path in (
        "/api/v1/listings/5",
        "/api/v1/listings/6",
        "/api/v1/listings/99",
        "/api/v1/collection/P999",
        "/api/v1/new/hidden",
    ):
        got = client.get(path)
        assert got.status_code == 404 and set(got.json()) == {"error"}, path
    assert client.get("/api/v1/listings/one").status_code == 422
    text = client.get("/api/v1/new/other").text
    assert "javascript:" not in text and "Hidden one" not in text and "Not judged" not in text


def test_a_listing_opens_at_once_and_its_shop_page_is_read_behind_it(made, monkeypatch):
    client, db, _ = made
    seed(db)
    listing(
        db, 10, "Sample Figures", "Gull at dawn", 2, detail="", first_seen="2026-01-01 06:00:00"
    )
    listing(
        db, 11, "Sample Figures", "Gull at dusk", 2, detail="", first_seen="2026-01-01 06:00:00"
    )
    go, asked = threading.Event(), []

    def fill(db, _s, _model, r):
        asked.append(r["id"])
        assert go.wait(5)
        if r["id"] == 10:  # 11's page could not be read
            whole = {"photos": ["d10a.jpg"], "text": "Resin.", "complete": True, "tries": 1}
            db.run("UPDATE listings SET detail = ? WHERE id = 10", json.dumps(whole))

    monkeypatch.setattr(sweep, "fill_detail", fill)
    first = client.get("/api/v1/listings/10").json()
    assert first["reading"] == phone.READING and first["photos"] == ["/img/p10.jpg"]
    assert client.get("/api/v1/listings/10").json()["reading"] and asked == [10]  # one read
    assert client.get("/api/v1/listings/11").json()["reading"]
    go.set()
    for path in ("/api/v1/listings/10", "/api/v1/listings/11"):
        end = time.monotonic() + 5
        while (got := client.get(path).json())["reading"] and time.monotonic() < end:
            time.sleep(0.01)
        assert got["reading"] == "", path
    assert client.get("/api/v1/listings/10").json()["photos"] == ["/img/d10a.jpg"]
    # a page that could not be read is not read again on the next ask
    assert sorted(asked) == [10, 11]


def test_nothing_loaded_yet_is_said_so(made):
    client, _, _ = made
    assert client.get("/api/v1/shelf").json()["loaded"] is False
    assert client.get("/api/v1/new").json()["groups"][0]["count"] == 0
    assert client.get("/api/v1/likes").json()["franchises"] == []


def test_likes_are_saved_from_the_phone_as_from_the_page(made):
    client, db, _ = made
    seed(db)
    got = client.get("/api/v1/likes").json()
    body = {
        "seen": got["version"],
        "characters": [
            {"name": "Sky Pirates", "text": "Captain Wren\nGull, Mate Finch"},
            {"name": " Star Rangers ", "text": "Ranger Vale"},
        ],
        "never": "Grim Baron, Count Dusk",
        "notes": "Big bases are fine.\n\n",
    }
    saved = client.put("/api/v1/likes", json=body)
    assert saved.status_code == 200
    p = profile.load(db)
    assert p["characters"] == {
        "Sky Pirates": ["Captain Wren", "Gull", "Mate Finch"],
        "Star Rangers": ["Ranger Vale"],
    }
    # A franchise new to the likes is added with none owned; one left off keeps its count.
    assert p["franchises"] == {"Sky Pirates": 2, "Moon Knights": 1, "Star Rangers": 0}
    assert p["never"] == ["Grim Baron", "Count Dusk"] and p["notes"] == ["Big bases are fine."]
    assert p["studios"] == {"Example Works": 1}
    assert saved.json()["version"] == profile.current(db) != got["version"]
    # The same body again was made from likes that have since changed.
    stale = client.put("/api/v1/likes", json=body | {"never": "Nobody"})
    assert stale.status_code == 409
    assert stale.json() == {
        "error": "This has changed since it was loaded. Reload it.",
        "current": profile.current(db),
    }
    assert profile.load(db)["never"] == ["Grim Baron", "Count Dusk"]


def test_a_likes_write_that_is_not_allowed_or_not_readable_changes_nothing(made):
    client, db, _ = made
    seed(db)
    before = profile.load(db)
    seen = client.get("/api/v1/likes").json()["version"]
    blank = {"seen": seen, "characters": [{"name": "  ", "text": "x"}], "never": "", "notes": ""}
    refused = client.put("/api/v1/likes", json=blank)
    assert refused.status_code == 422 and refused.json() == {"error": "A franchise needs a name."}
    unreadable = client.put("/api/v1/likes", json={"seen": seen, "never": 3})
    assert unreadable.status_code == 422 and set(unreadable.json()) == {"error"}
    assert profile.load(db) == before


def test_check_the_shops_now_starts_one_sweep(made):
    client, db, started = made
    got = client.post("/api/v1/sweep")
    assert (got.status_code, got.json()) == (202, {"started": True})
    for _ in range(50):  # the sweep runs on its own thread
        if started:
            break
        time.sleep(0.02)
    assert started == ["manual"]
    with runs.only(db):  # a sweep the Runs page, the schedule or a command started
        busy = client.post("/api/v1/sweep")
    assert busy.status_code == 422 and busy.json() == {"error": "A sweep is already running."}
    assert started == ["manual"]


def test_pages_still_render_after_the_shared_reads(made):
    client, db, _ = made
    seed(db)
    for path in ("/", "/?show=open&franchise=-", "/orders", "/item/P002", "/new", "/listing/1"):
        assert client.get(path).status_code == 200, path
    item = client.get("/item/P002").text
    assert "£145.50 (185.00 USD)" in item and "Box 1" not in item and "No reference" in item
    assert "Box 1 · Example Post · delivered" in client.get("/item/P001").text
    assert "No price shown" in client.get("/new").text


def test_a_piece_is_worded_as_its_page_words_it(made):
    client, db, _ = made
    seed(db)
    p = client.get("/api/v1/collection/P002").json()
    assert p["bought"] == "Sat 20 Dec 2025"
    assert p["state"] == "Chase: no dispatch date"
    assert {"label": "Bought", "value": "Sat 20 Dec 2025"} in p["facts"]
    page = client.get("/item/P002").text
    assert "Sat 20 Dec 2025" in page and "Chase: no dispatch date" in page
    shelf = client.get("/collection").text
    assert "Chase: no dispatch date" in shelf and "chase: no dispatch date" not in shelf


def test_a_listing_is_rated_from_the_phone(made):
    client, db, _ = made
    seed(db)
    bad = client.put("/api/v1/listings/7/vote", json={"rating": "bad", "reasons": ["style"]})
    assert bad.json() == fixture("vote.json")
    # rated bad it leaves the phone's Today and New; its own page still opens, with the rating
    assert [c["id"] for c in client.get("/api/v1/today").json()["groups"][0]["items"]] == [1]
    assert 7 not in [c["id"] for c in client.get("/api/v1/new/picks").json()["items"]]
    assert client.get("/api/v1/listings/7").json()["vote"] == bad.json()["vote"]
    assert 'id="l7"' not in client.get("/today").text
    # good replaces it and carries no reason; clearing leaves none
    good = client.put("/api/v1/listings/7/vote", json={"rating": "good", "reasons": ["style"]})
    assert good.json()["vote"] == {"rating": "good", "reasons": [], "word": "Good"}
    # a swipe on the phone says bad and no more
    bare = client.put("/api/v1/listings/7/vote", json={"rating": "bad", "reasons": []})
    assert bare.json()["vote"] == {"rating": "bad", "reasons": [], "word": "Bad"}
    assert votes.for_prompt(db)[0] == {
        "name": "Gull and Captain Wren duo",
        "shop": "Sample Figures",
        "rating": "bad",
        "why": [],
    }
    assert client.get("/listing/7").status_code == 200 and client.get("/today").status_code == 200
    assert client.delete("/api/v1/listings/7/vote").json()["vote"] is None
    assert votes.of(db, [7]) == {}
    # bad on the second shop's listing of a statue puts the statue away too
    votes.clear(db, 1)  # the seed's good on the first listing would stand over it
    votes.put(db, 2, "bad")
    assert [c["id"] for c in client.get("/api/v1/today").json()["groups"][0]["items"]] == [7]
    # the first listing's page reads that one rating and writes to it
    assert client.get("/api/v1/listings/1").json()["vote"]["rating"] == "bad"
    client.post("/listing/1/vote", data={"rating": "bad:style"})
    assert votes.of(db, [1, 2]) == {
        2: {"rating": "bad", "reasons": ["style"], "word": "Bad: Not a style I like"}
    }
    assert (
        client.delete("/api/v1/listings/1/vote").json()["vote"] is None and votes.of(db, [2]) == {}
    )
    # both rated before they were linked: either one's page edits the one rating, and the
    # other is gone
    votes.put(db, 1, "good")
    votes.put(db, 2, "good")
    # clearing through a listing no longer shown leaves its shown twin's rating alone
    db.run("UPDATE listings SET dropped = 1 WHERE id = 2")
    client.delete("/api/v1/listings/2/vote")
    assert sorted(votes.of(db, [1, 2])) == [1]
    db.run("UPDATE listings SET dropped = 0 WHERE id = 2")
    votes.put(db, 2, "good")
    # a rating that is refused clears nothing
    assert client.put("/api/v1/listings/2/vote", json={"rating": "great"}).status_code == 422
    assert sorted(votes.of(db, [1, 2])) == [1, 2]
    bad = client.put("/api/v1/listings/2/vote", json={"rating": "bad", "reasons": []})
    assert bad.json()["vote"]["rating"] == "bad" and list(votes.of(db, [1, 2])) == [1]
    assert [c["id"] for c in client.get("/api/v1/today").json()["groups"][0]["items"]] == [7]
    client.post("/listing/1/vote", data={"rating": "good"})
    assert [c["id"] for c in client.get("/api/v1/today").json()["groups"][0]["items"]] == [1, 7]
    votes.clear(db, 2)
    # cleared, it is back
    assert [c["id"] for c in client.get("/api/v1/today").json()["groups"][0]["items"]] == [1, 7]


@pytest.mark.parametrize(
    "listing_id, body, status",
    [
        (7, {"rating": "bad", "reasons": ["made up"]}, 422),
        (7, {"rating": "great"}, 422),
        (5, {"rating": "good"}, 404),  # dropped: it has no page
        (6, {"rating": "good"}, 404),  # not judged yet
        (99, {"rating": "good"}, 404),
    ],
)
def test_a_rating_that_is_not_one_changes_nothing(made, listing_id, body, status):
    client, db, _ = made
    seed(db)
    before = db.all("SELECT * FROM votes ORDER BY listing_id")
    refused = client.put(f"/api/v1/listings/{listing_id}/vote", json=body)
    assert refused.status_code == status and refused.json()["error"]
    assert db.all("SELECT * FROM votes ORDER BY listing_id") == before


def test_today_is_home_and_opens_in_the_viewer_where_a_rating_returns_to_its_place(made):
    client, db, _ = made
    seed(db)
    home = client.get("/", follow_redirects=False)
    assert (home.status_code, home.headers["location"]) == (307, "/today")
    page = client.get("/today").text
    # the viewer over the cards: each of the mail's statues once, with Good, Bad and its place
    assert 'class="loupe loupe-whole"' in page and page.count('name="at"') == 2
    assert 'name="return" value="/today"' in page and page.count('<form class="rating"') == 4
    form = {"rating": "good", "return": "/today", "at": "1"}
    went = client.post("/listing/7/vote", data=form, follow_redirects=False)
    assert (went.status_code, went.headers["location"]) == (303, "/today?view=viewer#at1")
    assert votes.of(db, [7])[7]["rating"] == "good"
    # a place is only for the two pages with a viewer, and is a number
    went = client.post(
        "/listing/7/vote", data=form | {"return": "//elsewhere"}, follow_redirects=False
    )
    assert went.headers["location"] == "/listing/7"
    assert client.post("/listing/7/vote", data=form | {"at": "-1"}).status_code == 422
    # the viewer's Bad gives no reason, and pressing it again clears it
    went = client.post("/listing/7/vote", data=form | {"rating": "bad"}, follow_redirects=False)
    assert went.headers["location"] == "/today?view=viewer#at1"
    assert (votes.of(db, [7])[7]["rating"], votes.of(db, [7])[7]["reasons"]) == ("bad", [])
    own = client.get("/listing/7").text  # put away, its own page takes the Bad off
    assert "Clear rating" in own and 'id="l7"' not in client.get("/today?view=cards").text
    version = own.split('name="version" value="')[-1].split('"')[0]
    client.post("/listing/7/vote", data={"rating": "bad", "version": version})
    assert votes.of(db, [7]) == {} and "Clear rating" not in client.get("/listing/7").text
    # New's search comes back with the place, and Today's card in the view it was drawn in
    sought = {"rating": "good", "return": "/new", "at": "0", "q": "captain wren"}
    went = client.post("/listing/7/vote", data=sought, follow_redirects=False)
    assert went.headers["location"] == "/new?view=viewer&q=captain+wren#at0"
    for view, where in (("cards", "/today?view=cards#l7"), ("nope", "/today#l7")):
        card = {"rating": "good", "return": "/today", "view": view}
        went = client.post("/listing/7/vote", data=card, follow_redirects=False)
        assert went.headers["location"] == where
    assert 'name="view" value="photos"' in client.get("/today?view=photos").text
    # an old link to the Collection with its filters still opens it
    old = client.get("/?show=have", follow_redirects=False)
    assert old.headers["location"] == "/collection?show=have"
    # New opens as cards until Settings says otherwise; every view draws the same statues
    assert "loupe-whole" not in client.get("/new").text
    assert 'name="return" value="/new"' in client.get("/new?view=viewer").text
    assert "<table" in client.get("/new?view=list").text
    # Today's list keeps the rating, New's search keeps the view when it is cleared
    assert client.get("/today?view=list").text.count('<form class="rating"') == 2
    assert '<form class="rating"' not in client.get("/today?view=cards").text  # an overview
    assert 'href="/new?view=list"' in client.get("/new?view=list&q=wren").text
    assert "grid-big" in client.get("/new?view=photos").text
    assert "grid-big" not in client.get("/new?view=cards").text
    settings = client.get("/settings").text
    assert "Home page" in settings and ">Viewer</option>" in settings
    saved = client.post(
        "/settings", data={"new": "viewer", "_home": "/collection"}, follow_redirects=False
    )
    assert saved.status_code == 303 and "loupe-whole" in client.get("/new").text
    assert client.get("/", follow_redirects=False).headers["location"] == "/collection"


def test_the_last_mail_is_rated_on_its_page(made):
    client, db, _ = made
    seed(db)
    page = client.get("/today?view=photos").text
    # the mail's cards only, each with its buttons, showing what is on record; the one
    # rated bad is put away, and its own page still shows the rating
    assert page.count('<form class="rating"') == 2 and "Gull night version" not in page
    assert 'action="/listing/1/vote"' in page and 'value="good" aria-pressed="true"' in page
    assert 'id="l4"' not in page
    assert "Bad: Not a character I collect, Too expensive" in client.get("/listing/4").text
    assert '<form class="rating"' not in client.get("/new").text
    form = {"rating": "bad:style", "return": "/today"}
    went = client.post("/listing/7/vote", data=form, follow_redirects=False)
    assert (went.status_code, went.headers["location"]) == (303, "/today#l7")
    assert votes.of(db, [7])[7]["reasons"] == ["style"]
    # a second reason is added, and pressing each again takes it away, the last one clearing
    client.post("/listing/7/vote", data={"rating": "bad:price"})
    assert votes.of(db, [7])[7]["word"] == "Bad: Not a style I like, Too expensive"
    client.post("/listing/7/vote", data={"rating": "bad:style"})
    back = client.post("/listing/7/vote", data={"rating": "bad:price"}, follow_redirects=False)
    assert back.headers["location"] == "/listing/7" and votes.of(db, [7]) == {}
    # pressing Good twice sets and clears; what is not shown or not a rating is refused
    client.post("/listing/7/vote", data={"rating": "good"})
    assert votes.of(db, [7])[7]["rating"] == "good"
    client.post("/listing/7/vote", data={"rating": "good"})
    assert votes.of(db, [7]) == {}
    assert client.post("/listing/5/vote", data={"rating": "good"}).status_code == 404
    assert client.post("/listing/7/vote", data={"rating": "bad:made up"}).status_code == 400
    assert 'action="/listing/7/vote"' in client.get("/listing/7").text


def test_the_judge_reads_the_latest_ratings(made):
    _, db, _ = made
    seed(db)
    assert votes.for_prompt(db) == [
        {
            "name": "Robot pilot",
            "shop": "Example Collectibles",
            "rating": "bad",
            "why": ["Not a character I collect", "Too expensive"],
        },
        {"name": "Captain Wren on deck", "shop": "Example Collectibles", "rating": "good"},
    ]
    # a shop's later rename does not put the rating on a name that was never rated
    db.run("UPDATE listings SET name = 'Grim Baron' WHERE id = 1")
    assert votes.for_prompt(db)[1]["name"] == "Captain Wren on deck"
    told = judge._rated(votes.for_prompt(db))  # pylint: disable=protected-access
    assert told.startswith("Rated good:\n- ") and '"Captain Wren on deck" at ' in told
    assert "Rated bad:\n- " in told and ": Not a character I collect, Too expensive" in told
    assert judge._rated([]) == ""  # pylint: disable=protected-access


def test_a_rating_pressed_in_an_older_mail_is_recorded_once_and_undone(made):
    client, db, _ = made
    seed(db)
    s = config.load()
    good, bad = [url for _, url, _ in verdict.mail(db, s.common, sweep.MAIL_RATE, listing=7)]
    path = bad[bad.index("/mail/rate") :]
    press = {"sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}
    # a fetch that is no press (a preview, a scanner) records nothing and offers the button
    assert "Record it" in client.get(path).text and votes.of(db, [7]) == {}
    # a link the app did not sign is refused
    assert client.get(path.replace("listing=7", "listing=1"), headers=press).status_code == 400
    done = client.get(path, headers=press).text
    assert "Rated bad" in done and votes.of(db, [7])[7]["rating"] == "bad"
    assert 'id="l7"' not in client.get("/today").text  # put away, as from the page
    at = db.one("SELECT at FROM votes WHERE listing_id = 7")["at"]
    db.run("UPDATE votes SET at = 'earlier' WHERE listing_id = 7")
    client.get(path, headers=press)  # pressed again: nothing is written
    assert db.one("SELECT at FROM votes WHERE listing_id = 7")["at"] == "earlier"
    db.run("UPDATE votes SET at = ? WHERE listing_id = 7", at)
    # Undo posts back what the page holds, and the listing is unrated and listed again
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', done)) | {"undo": "1"}
    assert "Rating removed" in client.post("/mail/rate", data=form).text
    assert votes.of(db, [7]) == {} and 'id="l7"' in client.get("/today").text
    # Good over a bad with reasons, then Undo: the bad and its reasons are back
    good4 = [url for _, url, _ in verdict.mail(db, s.common, sweep.MAIL_RATE, listing=4)][0]
    done = client.get(good4[good4.index("/mail/rate") :], headers=press).text
    assert votes.of(db, [4])[4]["rating"] == "good"
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', done)) | {"undo": "1"}
    # an Undo after the rating changed elsewhere changes nothing
    votes.put(db, 4, "bad", ["style"])
    assert "Left as it is" in client.post("/mail/rate", data=form).text
    assert votes.of(db, [4])[4]["reasons"] == ["style"]
    # pressed on what it is now, Undo puts back that rating and its reason
    done = client.get(good4[good4.index("/mail/rate") :], headers=press).text
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', done)) | {"undo": "1"}
    assert "Rating put back" in client.post("/mail/rate", data=form).text
    assert votes.of(db, [4])[4]["word"] == "Bad: Not a style I like"
    # a reason added on the page after a press makes that press's Undo stale
    done = client.get(path, headers=press).text  # Bad on 7 again
    form7 = dict(re.findall(r'name="(\w+)" value="([^"]*)"', done)) | {"undo": "1"}
    client.post("/listing/7/vote", data={"rating": "bad:price"})
    assert "Left as it is" in client.post("/mail/rate", data=form7).text
    assert votes.of(db, [7])[7]["reasons"] == ["price"]
    # the same Undo sent twice does nothing the second time
    assert "Left as it is" in client.post("/mail/rate", data=form).text
    # a listing with no page is a 404
    gone = verdict.mail(db, s.common, sweep.MAIL_RATE, listing=5)[0][1]
    assert client.get(gone[gone.index("/mail/rate") :], headers=press).status_code == 404
    assert good != bad


def test_every_listing_a_mail_named_is_rated_on_one_page(made):
    client, db, _ = made
    seed(db)
    link = sweep.rate_link(db, config.load(), [{"id": 7}], [{"id": 1}, {"id": 5}])
    path = link[link.index("/rate?") :]
    page = client.get(path).text
    # in the mail's order; 5 is dropped, so it is said to be gone, not drawn
    assert page.index('id="rate-0"') < page.index('id="rate-1"') and 'id="rate-2"' not in page
    assert "1 item from this mail is no longer here" in page
    assert 'value="good"' in page and 'value="maybe"' not in page  # Good and Bad only
    k, sig = dict(re.findall(r'name="(k|sig)" value="([^"]*)"', page)).values()
    # the page offers a link to the app, which reads the same list through the API
    iphone = {"user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X)"}
    client.get("/api/v1/status", headers={"user-agent": "Okimono/0.4.11 (21; iOS 27.2)"})
    handed = client.get(path, headers=iphone, follow_redirects=False)
    assert handed.status_code == 200 and 'href="okimono://rate?k=' in handed.text
    assert 'id="rate-0"' in handed.text
    listed = client.get("/api/v1/rate", params={"k": k, "sig": sig}).json()
    assert [i["item"] for i in listed["items"]] == [0, 1] and listed["listed"] == 3
    js = {"accept": "application/json"}

    def press(item, rating, seen, **headers):
        form = {"k": k, "sig": sig, "item": item, "rating": rating, "seen": seen}
        return client.post("/rate", data=form, headers=js | headers)

    done = press(0, "good", 0)
    assert done.status_code == 200 and votes.of(db, [7])[7]["rating"] == "good"
    seen = done.json()["version"]
    again = press(0, "good", seen)  # the same again takes it off
    assert again.json()["rating"] == "" and votes.of(db, [7]) == {}
    stale = press(0, "good", seen)  # from the page before that
    assert stale.status_code == 409 and "changed elsewhere" in stale.json()["said"]
    assert votes.of(db, [7]) == {}
    assert press(0, "good", 0, **{"sec-fetch-site": "cross-site"}).status_code == 403
    assert press(2, "good", 0).status_code == 404 and votes.of(db, [5]) == {}
    assert votes.of(db, [7]) == {}
    # without script the page comes back to the item
    form = {"k": k, "sig": sig, "item": 1, "rating": "bad", "seen": 0}  # 1 is rated good
    back = client.post("/rate", data=form, follow_redirects=False).headers["location"]
    assert "said=changed" in back and back.endswith("#rate-1")
    assert votes.of(db, [1])[1]["rating"] == "good"


def test_the_phone_is_refused_a_rating_made_from_a_stale_version(made):
    client, db, _ = made
    seed(db)
    seen = client.get("/api/v1/listings/1").json()["vote_version"]
    votes.put(db, 1, "bad")  # changed elsewhere since the phone read it
    late = client.put("/api/v1/listings/1/vote", json={"rating": "good", "version": seen})
    assert (
        late.status_code == 409
        and late.json()["current"] == client.get("/api/v1/listings/1").json()["vote_version"]
    )
    assert votes.of(db, [1])[1]["rating"] == "bad"
    # a listing never rated reads as version 0, and a first rating from that is taken
    first = {"rating": "good", "version": votes.rev(db, 7)}
    assert (
        first["version"] == 0
        and client.put("/api/v1/listings/7/vote", json=first).status_code == 200
    )
    now = {"rating": "good", "version": late.json()["current"]}
    assert client.put("/api/v1/listings/1/vote", json=now).json()["vote"]["rating"] == "good"


def test_ratings_from_before_the_version_are_all_kept(tmp_path):
    path = tmp_path / "okimono.db"
    c = sqlite3.connect(path)
    c.executescript(
        "CREATE TABLE votes (listing_id INTEGER PRIMARY KEY, rating TEXT NOT NULL,"
        " reasons TEXT NOT NULL DEFAULT '[]', at TEXT NOT NULL, name TEXT NOT NULL DEFAULT '');"
        "INSERT INTO votes VALUES (1, 'good', '[]', '2026-01-02 07:00:00', 'A');"
        """INSERT INTO votes VALUES (4, 'bad', '["price"]', '2026-01-03 08:00:00', 'B');"""
    )
    c.commit()
    c.close()
    db = open_db(path)
    kept = [tuple(r) for r in db.all("SELECT listing_id, rating, reasons, at, name FROM votes")]
    assert kept == [
        (1, "good", "[]", "2026-01-02 07:00:00", "A"),
        (4, "bad", '["price"]', "2026-01-03 08:00:00", "B"),
    ]
    assert votes.rev(db, 4) > votes.rev(db, 1) > 0
    assert votes.of(open_db(path), [4])[4]["reasons"] == ["price"]  # opened again, unchanged


def test_the_last_mail_is_resent_as_it_looks_now_writing_nothing(made, monkeypatch, capsys):
    from okimono import __main__ as cli

    _, db, _ = made
    seed(db)
    monkeypatch.setenv("OKIMONO_PUBLIC_URL", "https://okimono.example.test")
    monkeypatch.setenv("OKIMONO_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("OKIMONO_MAIL_FROM", "noreply@example.test")
    monkeypatch.setenv("OKIMONO_MAIL_TO", "me@example.test")
    db.put(sweep.LAST_MAIL, db.get(sweep.LAST_MAIL, {}) | {"subject": "Okimono: 2 for you"})
    sweep.rate_link(
        db, config.load(), [{"id": 1}], []
    )  # the signing key, there since the first mail
    sent = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a: sent.append(a) or "sent")
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: pytest.fail("no alert"))
    path = config.load().common.db_path

    def everything():
        with sqlite3.connect(path) as c:
            return list(c.iterdump())

    before = everything()
    assert cli.main(["resend"]) == 0
    assert everything() == before
    assert len(sent) == 1
    _, _, _, to, subject, html, *_ = sent[0]
    assert (to, subject) == ("me@example.test", "Okimono: 2 for you (resent)")
    # the statue two shops list has a line for each
    assert ">Example Collectibles</a>" in html and ">Sample Figures</a>" in html
    assert "Robot pilot" not in html and "/mail/rate" not in html  # 4 is rated bad
    assert html.count("/rate?k=") == 1 and "Open in Okimono" in html  # the one button
    assert "1 of 2 picks from several shops" in capsys.readouterr().out
    # with nothing mailed yet there is nothing to resend
    db.run("DELETE FROM kv WHERE key = ?", sweep.LAST_MAIL)
    assert cli.main(["resend"]) == 1 and len(sent) == 1


def test_the_last_mail_is_whole_however_old_its_listings(made, monkeypatch):
    client, db, _ = made
    seed(db)
    monkeypatch.setattr(views, "NEW_LIMIT", 0)  # New holds none of them
    assert client.get("/api/v1/new/picks").json()["items"] == []
    groups = client.get("/api/v1/today").json()["groups"]
    assert [[c["id"] for c in g["items"]] for g in groups] == [[1, 7], []]  # 4 is rated bad


def test_today_lists_its_picks_in_the_order_the_mail_did(made):
    client, db, _ = made
    seed(db)
    # the mail listed the duo first, and the statue two shops list by its second listing
    db.put(sweep.LAST_MAIL, {"ids": [7, 2, 4], "at": "2026-01-02 07:03:00", "sent": True})
    groups = client.get("/api/v1/today").json()["groups"]
    assert [[c["id"] for c in g["items"]] for g in groups] == [[7, 1], []]  # 4 is rated bad


def test_new_counts_only_what_was_not_looked_at(made):
    client, db, _ = made
    seed(db)

    def unseen():
        return {g["key"]: g["unseen"] for g in client.get("/api/v1/new").json()["groups"]}

    before = client.get("/api/v1/new").json()
    ids = [c["id"] for c in client.get("/api/v1/new/picks").json()["items"]]
    assert ids and unseen()["picks"] == len(ids) - 1  # the rated statue is not counted
    seen_at = None
    for _ in range(2):
        r = client.post("/api/v1/new/seen", json={"ids": ids + [999]})
        assert r.status_code == 200
        row = db.one("SELECT seen FROM listings WHERE id = ?", ids[-1])
        seen_at = seen_at or row["seen"]
        assert row["seen"] == seen_at  # the first time stays
    assert unseen()["picks"] == 0
    after = r.json()
    for b, a in zip(before["groups"], after["groups"]):
        assert b["count"] == a["count"]
    assert len(client.get("/api/v1/new/picks").json()["items"]) == len(ids)
    # a second shop's listing joining a seen statue does not bring the count back
    listing(db, 20, "Other Shop", "Captain Wren on deck again", 3, twin_of=ids[0])
    assert unseen()["picks"] == 0
    for bad in (list(range(1, 302)), [2**63], [True]):
        assert client.post("/api/v1/new/seen", json={"ids": bad}).status_code == 422
    # a statue stays seen when the listing that was looked at is later hidden
    listing(db, 30, "Other Shop", "Lantern keeper", 3)
    listing(db, 31, "Sample Figures", "Lantern keeper statue", 3, twin_of=30)
    client.post("/api/v1/new/seen", json={"ids": [31]})
    db.run("UPDATE listings SET dropped = 1 WHERE id = 31")
    assert unseen()["picks"] == 0


def test_an_existing_database_gets_the_seen_column(tmp_path):
    path = tmp_path / "okimono.db"
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE listings (id INTEGER PRIMARY KEY, source TEXT, key TEXT, first_seen TEXT)"
    )
    c.commit()
    c.close()
    assert "seen" in [r[1] for r in open_db(path).all("PRAGMA table_info(listings)")]


def test_only_one_first_rating_can_win(made):
    _, db, _ = made
    seed(db)
    start = threading.Barrier(2)

    def rate(value):
        start.wait(timeout=5)
        try:
            return votes.put(db, 7, value, seen=0)
        except verdict.Stale:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(rate, ["good", "bad"]))
    assert sum(bool(r) for r in results) == 1
    assert votes.of(db, [7])[7]["rating"] == ("good" if results[0] else "bad")


def test_failure_writing_reasons_rolls_back_verdict_and_revision(made):
    _, db, _ = made
    seed(db)
    previous = db.one("SELECT * FROM votes WHERE listing_id = 4")
    db.run(
        "CREATE TRIGGER fail_reason BEFORE UPDATE OF reasons ON votes "
        " BEGIN SELECT RAISE(ABORT, 'test rollback'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="test rollback"):
        votes.put(db, 4, "good", seen=previous["rev"])
    assert db.one("SELECT * FROM votes WHERE listing_id = 4") == previous


def test_a_later_twin_vote_survives_stale_undo_and_a_stale_page(made):
    client, db, _ = made
    seed(db)
    target = "/api/v1/listings/1/vote"
    page = client.get("/listing/1").text
    version = int(re.search(r'name="version" value="(\d+)"', page).group(1))
    assert client.get("/api/v1/listings/2").json()["vote_version"] == version
    votes.put(db, 2, "bad", ["price"])
    stale = client.put(target, json={"rating": "", "version": version})
    assert stale.status_code == 409
    assert client.delete(target, params={"version": version}).status_code == 409
    old = client.post("/listing/1/vote", data={"rating": "good", "version": version})
    assert old.status_code == 409
    assert votes.of(db, [2])[2]["reasons"] == ["price"]
    saved = client.put(target, json={"rating": "", "version": stale.json()["current"]})
    assert saved.json()["vote"] is None and not votes.of(db, [1, 2])
    assert saved.json()["vote_version"] == client.get("/api/v1/listings/1").json()["vote_version"]


def two_ratings(db):
    """One statue at two shops, each rated before they were known to be one."""
    listing(db, 20, "Example Collectibles", "Lantern keeper", 3)
    listing(db, 21, "Sample Figures", "Lantern keeper statue", 3, twin_of=20)
    votes.put(db, 20, "good")
    votes.put(db, 21, "bad", ["price"])
    return votes.of(db, [20, 21])


def test_undo_in_the_mail_puts_back_both_shops_ratings(made):
    client, db, _ = made
    seed(db)
    before = two_ratings(db)
    s = config.load()
    good, bad = [url for _, url, _ in verdict.mail(db, s.common, sweep.MAIL_RATE, listing=21)]
    press = {"sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}
    for url, after in ((bad, {20: "bad"}), (good, {20: "good", 21: "bad"})):  # good changes nothing
        done = client.get(url[url.index("/mail/rate") :], headers=press).text
        assert {k: v["rating"] for k, v in votes.of(db, [20, 21]).items()} == after
        form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', done)) | {"undo": "1"}
        assert "Rating put back" in client.post("/mail/rate", data=form).text
        assert votes.of(db, [20, 21]) == before


@pytest.mark.parametrize("rating", ["bad", ""])
def test_undo_on_the_phone_puts_back_both_shops_ratings(made, rating):
    client, db, _ = made
    seed(db)
    before = two_ratings(db)
    target = "/api/v1/listings/21/vote"
    version = client.get("/api/v1/listings/21").json()["vote_version"]
    left = client.put(target, json={"rating": rating, "version": version}).json()["vote_version"]
    assert 21 not in votes.of(db, [20, 21])
    back = client.put(target, json={"rating": "good", "version": left})
    assert back.status_code == 200 and votes.of(db, [20, 21]) == before


def test_undo_puts_a_cleared_rating_back_on_the_shop_it_was_given_to(made):
    client, db, _ = made
    seed(db)
    listing(db, 20, "Example Collectibles", "Lantern keeper", 3)
    listing(db, 21, "Sample Figures", "Lantern keeper statue", 3, twin_of=20)
    votes.put(db, 20, "good")
    before = votes.of(db, [20, 21])
    target = "/api/v1/listings/21/vote"
    version = client.get("/api/v1/listings/21").json()["vote_version"]
    left = client.put(target, json={"rating": "", "version": version}).json()["vote_version"]
    assert not votes.of(db, [20, 21])
    client.put(target, json={"rating": "good", "version": left})
    assert votes.of(db, [20, 21]) == before


def test_a_new_rating_after_a_press_is_not_an_undo(made):
    client, db, _ = made
    seed(db)
    two_ratings(db)
    target = "/api/v1/listings/20/vote"
    version = client.get("/api/v1/listings/20").json()["vote_version"]
    left = client.put(target, json={"rating": "bad", "version": version}).json()["vote_version"]
    client.put(target, json={"rating": "bad", "reasons": ["style"], "version": left})
    client.put(target, json={"rating": "good"})
    assert set(votes.of(db, [20, 21])) == {20}
