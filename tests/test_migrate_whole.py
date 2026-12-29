"""An upgrade cut short is taken up whole by the next start. Every name here is made up."""

import pytest
from okimono import twins
from okimono.db import open_db

LINK = "https://img.example.test/a.jpg"


def test_a_column_and_what_is_carried_into_it_land_together_or_not_at_all(tmp_path, monkeypatch):
    path = tmp_path / "okimono.db"
    db = open_db(path)
    # As a release from before the votes had rev, the photo tries and the twin links.
    db.run("DROP TABLE votes")
    db.run(
        "CREATE TABLE votes (listing_id INTEGER PRIMARY KEY, rating TEXT NOT NULL,"
        " reasons TEXT NOT NULL DEFAULT '[]', at TEXT NOT NULL, name TEXT NOT NULL DEFAULT '')"
    )
    db.run("INSERT INTO votes (listing_id, rating, at) VALUES (1, 'good', '2026-01-02 07:00:00')")
    db.run("ALTER TABLE listings DROP COLUMN queued")
    db.run("INSERT INTO piece_photos (id, url) VALUES ('S001', ?)", LINK)
    db.put("photo_tries", {"S001": [LINK, "start"]})

    def shape():
        parts = ["SELECT type, name, sql FROM sqlite_master ORDER BY name"]
        parts += [f"SELECT * FROM {t}" for t in ("votes", "piece_photos", "kv")]
        return [tuple(r) for sql in parts for r in db.all(sql)]

    before = shape()

    def stop(_c):
        raise RuntimeError("stopped")

    with monkeypatch.context() as m:
        m.setattr(twins, "regroup", stop)
        with pytest.raises(RuntimeError):
            open_db(path)
    assert shape() == before
    db = open_db(path)
    assert db.one("SELECT rating, rev FROM votes")["rev"] > 0
    assert db.one("SELECT fetched FROM piece_photos")["fetched"] == f"try 3: {LINK}"
    assert db.get("photo_tries", None) is None
