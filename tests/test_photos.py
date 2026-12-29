"""Which photos are taken, and how often one is tried. A photo is a JPEG, PNG, WebP, GIF or AVIF
of up to 40 million pixels; any other is left out. Every name and address here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import base64
import io
import json
import struct
import threading
import zlib

import pytest
import test_app
from fastapi.testclient import TestClient
from fieldkit import collect, images, photos
from okimono import collection, sweep, web
from PIL import Image, ImageFile

env = test_app.env  # the shops, the model and the mail stubbed
page = test_app.page  # one mailed listing whose own page has two photos
DOWNLOAD = images.download  # the real one: the env fixture stubs it
LINK = "https://img.example.test/a.jpg"


def saved(kind):
    buf = io.BytesIO()
    Image.new("RGB", (40, 50), "red").save(buf, kind)
    return buf.getvalue()


def large_png(width=8000, height=5001):
    """A whole PNG of just over 40 million pixels, written by hand: one bit a pixel, all black,
    so it is a few kilobytes and is never held as a picture."""

    def chunk(name, data):
        check = struct.pack(">I", zlib.crc32(name + data))
        return struct.pack(">I", len(data)) + name + data + check

    rows = zlib.compress(bytes((1 + width // 8) * height))
    head = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", rows) + chunk(b"IEND", b"")


@pytest.fixture(params=["TIFF", "BMP", "large"])
def left_out(request):
    return large_png() if request.param == "large" else saved(request.param)


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP", "GIF"])
def test_a_photo_of_a_usual_kind_is_kept(tmp_path, kind):
    assert (tmp_path / sweep.full(saved(kind), tmp_path)).is_file()


def test_a_large_picture_is_left_out_before_its_pixels_are_read(tmp_path, monkeypatch):
    read = []
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda *_: read.append(1))
    raw = large_png()
    assert len(raw) < 20_000
    with pytest.raises(ValueError):
        sweep.full(raw, tmp_path)
    assert not read and not list(tmp_path.iterdir())


def test_a_stored_picture_over_the_limit_keeps_its_name_unread(tmp_path, monkeypatch):
    read = []
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda *_: read.append(1))
    (tmp_path / "big.jpg").write_bytes(large_png())
    assert sweep.unbar("big.jpg", tmp_path) == "big.jpg"
    assert not read and [p.name for p in tmp_path.iterdir()] == ["big.jpg"]


def test_a_listing_whose_photo_is_left_out_is_held(env, monkeypatch, left_out):
    s, db, state = env
    fetched = []

    def fetch(url, *_):
        fetched.append(url)
        return left_out if url.endswith("3.jpg") else saved("PNG")

    monkeypatch.setattr(images, "fetch", fetch)
    monkeypatch.setattr(images, "download", DOWNLOAD)
    sweep.run(db, s)
    shop = "https://shop.example"
    new = [collect.Item(k, f"Item {k}", f"{shop}/{k}", "", f"{shop}/{k}.jpg") for k in "34"]
    state["shop"] = ["1", "2", *new]
    run = sweep.run(db, s)
    assert db.one("SELECT status FROM runs WHERE id = ?", run)["status"] == "success"
    assert state["asked"] == ["Item 4"]  # not judged on its title
    assert test_app.subjects(state) == ["Okimono: 1 for you, 0 other new"]
    row = db.one("SELECT id, photo, judged FROM listings WHERE key = '3'")
    assert row["photo"] == "" and row["judged"] is None
    client = TestClient(web.create_app(s, db))
    assert client.get(f"/listing/{row['id']}").status_code == 404
    assert "Item 3" not in client.get("/new").text
    sweep.run(db, s)  # asked for once in each sweep, the kept one never again
    assert sorted(fetched) == [f"{shop}/{k}.jpg" for k in "334"]


def test_a_gallery_photo_that_is_left_out_is_tried_a_few_times(page, monkeypatch, left_out):
    s, db, _, reads, listing = page
    monkeypatch.setattr(
        images, "fetch", lambda url, *_: left_out if url.endswith("b.png") else saved("PNG")
    )
    model = test_app.FakeModel([{"drop": False}])
    for _ in range(sweep.MAX_DETAIL_TRIES + 2):
        shown = sweep.fill_detail(db, s, model, listing())
        assert len(shown["photos"]) == 1
    assert len(reads) == sweep.MAX_DETAIL_TRIES


def test_an_upload_that_is_left_out_is_refused(env, left_out):
    s, db, _ = env
    collection.replace(db, [{"id": "S001", "item": "Turtle statue", "state": "received"}])
    client = TestClient(web.create_app(s, db))
    sent = client.post("/item/S001/photo", files={"file": ("a.png", left_out)})
    assert sent.status_code == 400
    body = {"photo": base64.b64encode(left_out).decode()}
    assert client.post("/api/v1/collection/S001/photo", json=body).status_code == 422
    assert collection.find(db)[0]["photo"] == ""


@pytest.fixture
def linked(env, monkeypatch):
    """A piece whose photo comes from a link. ``start`` and ``load`` fetch as the app does and
    answer the links tried; ``serve`` maps a link to its bytes, and any other link fails."""
    s, db, _ = env
    collection.replace(
        db, [{"id": k, "item": f"Statue {k}", "state": "received"} for k in ("S001", "S002")]
    )
    tried, serve = [], {}

    def fetch(url, *_):
        assert db.one(
            "SELECT 1 FROM piece_photos WHERE fetched LIKE 'try _: ' || ?", url
        )  # noted first
        tried.append(url)
        if url not in serve:
            raise TimeoutError
        return serve[url]

    monkeypatch.setattr(images, "fetch", fetch)
    monkeypatch.setattr(images, "download", DOWNLOAD)
    monkeypatch.setattr(web.scheduler, "start", lambda *_a, **_k: None)
    monkeypatch.setattr(web.scheduler, "missed", lambda *_a: False)

    def done():
        for thread in threading.enumerate():
            if "(fetch)" in thread.name:
                thread.join(10)
        out = tried[:]
        tried.clear()
        return out

    def start():
        web.create_app(s, db, start_scheduler=True)
        return done()

    def load(links):
        client = TestClient(web.create_app(s, db))
        sent = {"file": ("photos.json", json.dumps(links))}
        client.post("/import", data={"kind": "photos"}, files=sent)
        return done()

    return db, start, load, serve


def test_a_link_that_fails_is_tried_three_times_by_starts_and_loads_together(linked):
    db, start, load, serve = linked
    assert load({"S001": LINK}) == [LINK]
    assert [start(), load({"S001": LINK}), start(), load({"S001": LINK})] == [
        [LINK],
        [LINK],
        [],
        [],
    ]
    newer = "https://img.example.test/b.jpg"
    serve[newer] = saved("PNG")
    assert load({"S001": newer}) == [newer]  # another link starts again
    assert collection.find(db)[0]["photo"] and start() == []


def test_a_linked_photo_that_is_left_out_leaves_the_piece_without_one(linked, left_out):
    db, start, load, serve = linked
    serve[LINK] = left_out
    assert load({"S001": LINK}) == [LINK]
    assert [start(), start(), start()] == [[LINK], [LINK], []]
    assert {i["photo"] for i in collection.find(db)} == {""}


def released(db, rows):
    """``piece_photos`` as v0.46.1 keeps it, with the rows (id, url, photo, fetched, attempt)."""
    db.run("ALTER TABLE piece_photos ADD COLUMN attempt TEXT NOT NULL DEFAULT ''")
    with db.tx() as c:
        c.executemany(
            "INSERT INTO piece_photos (id, url, photo, fetched, attempt) VALUES (?, ?, ?, ?, ?)",
            rows,
        )


def kept(db):
    return {
        r["id"]: tuple(r)[1:] for r in db.all("SELECT id, url, photo, fetched FROM piece_photos")
    }


def test_tries_an_earlier_version_recorded_are_counted_and_nothing_else_changes(linked):
    db, start, load, _ = linked
    at = {k: f"https://img.example.test/{k}.jpg" for k in ("spent", "part", "owed", "had", "new")}
    released(
        db,
        [
            ("spent", at["spent"], "", "", "start"),
            ("part", at["part"], "", "", "load"),
            ("owed", at["owed"], "", "", ""),  # never tried
            ("had", at["had"], "had.jpg", at["had"], ""),
            ("new", at["new"], "old.jpg", LINK, "start"),  # shows its last link's photo
            ("mine", "", "mine.jpg", "", ""),  # uploaded
        ],
    )
    want = {
        "spent": (at["spent"], "", f"try 3: {at['spent']}"),
        "part": (at["part"], "", f"try 1: {at['part']}"),
        "owed": (at["owed"], "", ""),
        "had": (at["had"], "had.jpg", at["had"]),
        "new": (at["new"], "old.jpg", f"try 3: {at['new']}"),
        "mine": ("", "mine.jpg", ""),
    }
    for _ in range(2):  # a second start converts nothing again
        web.open_db(db.path)
        assert kept(db) == want
    assert [start(), start(), start(), start()] == [
        [at["part"], at["owed"]],
        [at["part"], at["owed"]],
        [at["owed"]],
        [],
    ]
    assert load(at | {"mine": LINK}) == []
    assert kept(db)["mine"] == want["mine"] and kept(db)["new"][1] == "old.jpg"


@pytest.mark.parametrize("column", [False, True])
def test_tries_kept_in_one_value_before_the_column_are_counted(linked, column):
    """With the column there, an upgrade stopped before it carried the value over."""
    db, start, _, _ = linked
    photos.links(db, {"S001": LINK, "S002": LINK + "?new"})
    if column:
        released(db, [])
    db.put("photo_tries", {"S001": [LINK, "start"], "S002": [LINK, "start"]})
    web.open_db(db.path)
    assert db.get("photo_tries", None) is None
    assert start() == [LINK + "?new"]
    assert kept(db)["S001"] == (LINK, "", f"try 3: {LINK}")
