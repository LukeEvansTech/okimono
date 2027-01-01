"""The search boxes, on the pages and the phone. Every name, shop and note is invented."""

from html import unescape

import pytest
from okimono import collection, sweep, views
from test_phone import listing, made, seed  # noqa: F401  pylint: disable=unused-import


@pytest.fixture
def client(made):  # noqa: F811
    client, db, _ = made
    seed(db)
    return client, db


@pytest.mark.parametrize(
    "q, ids",
    [
        ("  ", ["P002", "P001", "P003"]),
        ("GULL works", ["P002"]),
        ("ec-1001", ["P001"]),
        ("deposit march", ["P002"]),
        ("sky pirates", ["P002", "P001"]),
        ("refunded", ["P003"]),
        ("gull bust", []),
        ("320", []),  # a price is not searched
    ],
)
def test_every_typed_word_is_somewhere_in_the_piece(client, q, ids):
    app, _ = client
    found = app.get("/api/v1/collection", params={"q": q}).json()
    assert [i["id"] for i in found["items"]] == ids
    assert app.get("/api/v1/shelf", params={"q": q}).json()["pieces"] == len(ids)
    page = app.get("/collection", params={"q": q}).text
    assert page.count('id="piece-') == len(ids) and 'id="results"' in page


def test_a_search_with_no_match_names_it_and_ignores_accents(client):
    app, db = client
    collection.replace(db, [{"id": "P9", "item": "Pokémon diorama", "state": "received"}])
    assert "Pokémon diorama" in unescape(app.get("/collection?q=POKEMON").text)
    page = unescape(app.get("/collection?q=+nowhere+").text)
    assert "Nothing matches “nowhere”" in page and 'id="results"' in page


def test_new_is_searched_past_the_newest_listings_it_holds(client, monkeypatch):
    app, db = client
    monkeypatch.setattr(views, "NEW_LIMIT", 2)
    listing(db, 20, "Example Collectibles", "Élan the Fox", 2, first_seen="2025-01-01 07:00:00")
    assert "Élan the Fox" not in app.get("/new").text
    assert "Élan the Fox" in app.get("/new?q=fox+elan").text
    found = app.get("/api/v1/new/picks?q=elan").json()
    assert (found["total"], found["items"][0]["id"]) == (1, 20)
    assert app.get("/api/v1/new/other?q=elan").json()["items"] == []
    nothing = unescape(app.get("/new?q=elan+gull").text)
    assert "No new listings match “elan gull”" in nothing and 'id="results"' in nothing


def test_a_statue_is_found_by_its_shops_together_and_a_hidden_one_is_not(client):
    app, _ = client
    # listing 1 is at one shop and its twin, 2, at the other
    found = app.get("/api/v1/new/picks", params={"q": "deck example sample"}).json()
    assert [c["id"] for c in found["items"]] == [1]
    for q in ("hidden one", "not judged", "robot"):  # dropped, unjudged, rated Bad
        assert not app.get("/api/v1/new/other", params={"q": q}).json()["items"], q


def test_the_lists_that_are_all_on_the_page_carry_their_words(client):
    app, db = client
    orders = app.get("/orders").text
    assert 'data-find="orders"' in orders and "Deposit paid in March." in orders
    assert "145" not in orders.split('data-q="')[1].split('"')[0]
    today = app.get("/today?view=cards").text  # the viewer has no search of its own
    assert 'data-find="picks rest"' in today and 'data-q="Captain Wren on deck' in today
    db.put(sweep.LAST_MAIL, {})
    assert "data-find" not in app.get("/today").text


def test_what_is_put_away_takes_no_place_among_the_newest(client, monkeypatch):
    app, db = client
    monkeypatch.setattr(views, "NEW_LIMIT", 1)
    listing(db, 20, "Example Collectibles", "Older fox", 2, first_seen="2025-01-01 07:00:00")
    listing(db, 21, "Example Collectibles", "Newer fox", 2, first_seen="2999-01-01 07:00:00")
    assert "Newer fox" in app.get("/new?q=fox").text
    db.run("INSERT INTO votes (listing_id, rating, at) VALUES (21, 'bad', '')")
    page = app.get("/new?q=fox").text
    assert "Older fox" in page and "Newer fox" not in page


@pytest.mark.parametrize("first, shown", [(None, []), ("good", [40])])
def test_a_statue_is_put_away_by_its_earliest_rating(client, first, shown):
    app, db = client
    for n in (40, 41):
        listing(db, n, "Example Collectibles", f"Heron {n}", 2, first_seen="2025-01-01 07:00:00")
    db.run("UPDATE listings SET twin_of = 40 WHERE id = 41")
    for n, rating in ((40, first), (41, "bad")):
        db.run("INSERT INTO votes (listing_id, rating, at) VALUES (?, ?, '')", n, rating)
    found = app.get("/api/v1/new/picks", params={"q": "heron"}).json()
    assert [c["id"] for c in found["items"]] == shown


def test_one_note_that_is_not_in_a_list_is_searched_whole(client):
    app, db = client
    lone = [("P1", "Fox", 5), ("P2", "Owl", "Chipped base")]
    collection.replace(
        db, [{"id": i, "item": n, "state": "received", "notes": note} for i, n, note in lone]
    )
    assert app.get("/").status_code == 200
    found = app.get("/api/v1/collection?q=chipped").json()
    assert [i["id"] for i in found["items"]] == ["P2"]
