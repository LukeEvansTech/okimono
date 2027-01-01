"""Browser form recovery and collection navigation using synthetic pieces."""

from html import unescape

import pytest
from fastapi.testclient import TestClient
from okimono import collection, config, profile, web
from okimono.db import open_db
from test_app import picture

HTML = {"accept": "text/html"}
SHELF = "/collection"
FILTERS = "?show=have&franchise=Series&vendor=Shop+%26+Co&q=Piece+%231"


@pytest.fixture
def collection_page(tmp_path, monkeypatch):
    monkeypatch.setenv("OKIMONO_DATA", str(tmp_path))
    monkeypatch.setenv("OKIMONO_PUBLIC_URL", "https://app.example.test")
    s = config.load()
    db = open_db(s.common.db_path)
    collection.replace(
        db,
        [
            {
                "id": "P1",
                "item": "Piece #1",
                "franchise": "Series",
                "state": "received",
                "vendor": "Shop & Co",
            }
        ],
    )
    return TestClient(web.create_app(s, db), base_url=s.common.public_url), db


def test_the_filtered_grid_round_trips_through_detail_and_photo_upload(collection_page):
    client, db = collection_page
    unwanted = "&return=https://elsewhere.invalid/&next=//elsewhere.invalid"
    item = "/item/P1" + FILTERS
    photo = "/item/P1/photo" + FILTERS
    shelf = unescape(client.get(SHELF + FILTERS + unwanted).text)
    assert 'id="piece-P1"' in shelf and f'href="{item}"' in shelf
    assert "elsewhere.invalid" not in shelf and "s.form.submit()" not in shelf
    detail = unescape(client.get(item + unwanted).text)
    assert f'href="{SHELF}{FILTERS}#piece-P1"' in detail and f'action="{photo}"' in detail
    assert "elsewhere.invalid" not in detail
    invalid = client.post(
        photo + unwanted, files={"file": ("bad.jpg", b"not a photo")}, headers=HTML
    )
    assert invalid.status_code == 400 and f'href="{item}#photo"' in unescape(invalid.text)
    assert not collection.find(db)[0]["photo"]
    saved = client.post(
        photo + unwanted, files={"file": ("a.jpg", picture("red"))}, follow_redirects=False
    )
    assert saved.status_code == 303 and saved.headers["location"] == item
    shown = client.get(item).text
    assert 'popovertarget="fk-zoom-piece"' in shown and 'aria-label="Enlarge Piece #1"' in shown
    db.run("DELETE FROM collection")
    for missing in (
        client.get(item + unwanted, headers=HTML),
        client.post(photo + unwanted, headers=HTML, files={"file": ("a.jpg", b"photo")}),
    ):
        assert missing.status_code == 404 and f'href="{SHELF}{FILTERS}"' in unescape(missing.text)
        assert "elsewhere.invalid" not in missing.text


@pytest.mark.parametrize("status", [400, 413, 422])
def test_import_errors_offer_correction_without_echoing_the_uploaded_file(
    collection_page, monkeypatch, status
):
    client, db = collection_page
    if status == 413:
        monkeypatch.setattr(web, "MAX_UPLOAD", 3)
    files = (
        {"file": ("sensitive.txt", b"private-payload")}
        if status != 422
        else {"file": (None, "private-payload")}
    )
    data = {"kind": "collection"}
    response = client.post("/import", files=files, data=data, headers=HTML)
    assert response.status_code == status and 'href="/runs"' in response.text
    assert (
        "Back to Runs" in response.text
        and "private-payload" not in response.text
        and "sensitive" not in response.text
    )
    assert "ValueError" not in response.text and "JSONDecodeError" not in response.text
    raw = client.post("/import", files=files, data=data)
    assert raw.status_code == status and "detail" in raw.json()
    assert collection.find(db)[0]["item"] == "Piece #1"


def test_a_stale_draft_is_readonly_and_only_current_values_will_be_submitted(collection_page):
    client, db = collection_page
    path = "/profile"
    start = {"seen": profile.current(db)}
    client.post(path, data=start | {"notes": "Someone saved this", "never": "Wheels"})
    draft = start | {
        "notes": "My unsaved <script> draft",
        "never": "Stamps",
        "chars:Series": "Child",
        "add_franchise": "Ocean",
        "add_characters": "Coral",
    }
    conflict = client.post(path, data=draft, headers=HTML)
    assert conflict.status_code == 409 and "Your unsaved edits" in conflict.text
    outside, current = conflict.text.split('<form class="stack"', 1)
    assert (
        "My unsaved &lt;script&gt; draft" in outside
        and "Stamps" in outside
        and "readonly" in outside
    )
    assert "My unsaved" not in current and "Someone saved this" in current and "Wheels" in current
    assert f'name="seen" value="{profile.current(db)}"' in current
    assert "My unsaved" not in client.get(path).text
    assert "Series" in outside and "Child" in outside and "Ocean" in outside and "Coral" in outside


def test_edits_to_an_existing_franchise_keep_the_separate_new_fields_on_conflict(collection_page):
    client, _ = collection_page
    form = {
        "seen": "old",
        "chars:Series": "First",
        "add_franchise": "Series",
        "add_characters": "Second",
    }
    r = client.post("/profile", data=form, headers=HTML)
    assert r.status_code == 409 and "First" in r.text and "Second" in r.text
    invalid = client.post("/profile", headers=HTML, files={"notes": ("sensitive.txt", b"private")})
    assert (
        invalid.status_code == 422
        and "sensitive" not in invalid.text
        and "private" not in invalid.text
    )
