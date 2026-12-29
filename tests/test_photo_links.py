"""An import of photo links is saved whole or not at all. Every address here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import asyncio
import json
import sqlite3

import pytest
import test_app
from fastapi.testclient import TestClient
from fieldkit.db import DB
from okimono import collection, web

env = test_app.env  # the shops, the model and the mail stubbed
OLD, NEW = "https://img.example.test/old.jpg", "https://img.example.test/new.jpg"
STORED = {
    "same": (OLD, "same.jpg", OLD, ""),
    "moved": (OLD, "moved.jpg", OLD, "load"),
    "mine": ("", "mine.jpg", "", ""),  # uploaded
}
IMPORT = {f"n{i}": f"https://img.example.test/{i}.jpg" for i in range(100)} | {
    "same": OLD,
    "moved": NEW,
    "mine": NEW,
}


def stored(db):
    rows = db.all("SELECT id, url, photo, fetched, attempt FROM piece_photos")
    return {r["id"]: tuple(r)[1:] for r in rows}


@pytest.fixture
def db(env):
    with env[1].tx() as c:
        c.executemany(
            "INSERT INTO piece_photos (id, url, photo, fetched, attempt) VALUES (?, ?, ?, ?, ?)",
            [(k, *v) for k, v in STORED.items()],
        )
    return env[1]


@pytest.fixture
def client(env, db, monkeypatch):
    """The app, and what its fetches would have started with."""
    started = []

    class Thread:
        def __init__(self, target, **_kw):
            self.name = target.__name__

        def start(self):
            started.append((self.name, stored(db)))

    app = web.create_app(env[0], db)
    monkeypatch.setattr(web.threading, "Thread", Thread)
    return TestClient(app), started


def send(client, links):
    file = {"file": ("photos.json", json.dumps(links))}
    return client.post("/import", data={"kind": "photos"}, files=file, follow_redirects=False)


def test_an_import_counts_what_it_changed_in_one_transaction(db, monkeypatch):
    opened, tx = [], DB.tx

    def counted(self):
        opened.append(1)
        return tx(self)

    with monkeypatch.context() as m:
        m.setattr(DB, "tx", counted)
        assert collection.photo_links(db, IMPORT) == 101
    assert len(opened) == 1
    now = stored(db)
    assert len(now) == 103 and now["n99"] == (IMPORT["n99"], "", "", "")
    assert now["same"] == STORED["same"] and now["mine"] == STORED["mine"]
    assert now["moved"] == (NEW, "moved.jpg", OLD, "")  # its photo stays until the new one is in
    assert collection.photo_links(db, IMPORT) == 0 and collection.photo_links(db, {}) == 0
    assert stored(db) == now


def test_a_write_that_fails_keeps_the_links_as_they_were_and_fetches_nothing(db, client):
    db.run(
        "CREATE TRIGGER stopped BEFORE INSERT ON piece_photos WHEN NEW.id = 'n50'"
        " BEGIN SELECT RAISE(ABORT, 'stopped'); END"
    )
    app, started = client
    with pytest.raises(sqlite3.IntegrityError):
        send(app, {"moved": NEW} | IMPORT)
    assert stored(db) == STORED and not started


def test_an_import_is_saved_off_the_request_loop_before_its_fetch_starts(db, client, monkeypatch):
    on_loop, links = [], collection.photo_links

    def noted(*args):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return links(*args)

    monkeypatch.setattr(collection, "photo_links", noted)
    app, started = client
    assert send(app, IMPORT).status_code == 303
    assert on_loop == [False]
    assert started == [("fetch_photos", stored(db))] and len(started[0][1]) == 103
    assert send(app, {"n1": "file:///x"}).status_code == 400 and len(started) == 1
