"""A statue's group always follows its recorded links, also when the process stops in between.
Every name here is made up."""

import sqlite3

import pytest
from okimono import twins
from okimono.db import open_db

SAME = "ff00ff00ff00ff00"


def add(db, *ids, photo_hash=SAME):
    for i in ids:
        db.run(
            "INSERT INTO listings (id, source, key, name, url, first_seen, last_seen, photo_hash)"
            " VALUES (?, ?, ?, ?, '', '2026-01-01 07:00:00', '2026-01-01 07:00:00', ?)",
            i,
            f"Shop {i}",
            str(i),
            f"Piece {i}",
            photo_hash,
        )


def group(db):
    return {r["id"]: r["twin_of"] for r in db.all("SELECT id, twin_of FROM listings ORDER BY id")}


def links(db):
    return [tuple(r) for r in db.all("SELECT a, b, how FROM twin_links ORDER BY a, b")]


@pytest.fixture
def path(tmp_path):
    return tmp_path / "okimono.db"


def linked(path):
    """Two listings joined by nothing but one photo."""
    db = open_db(path)
    add(db, 1, 2)
    one, two = db.all("SELECT * FROM listings ORDER BY id")
    twins.link(db, one, two, "photo", SAME)
    assert group(db) == {1: None, 2: 1}
    return db


def refuse_regrouping(db):
    """Fail the change to a group, after the change to its link: where a stop would land."""
    db.run(
        "CREATE TRIGGER stopped BEFORE UPDATE OF twin_of ON listings"
        " BEGIN SELECT RAISE(ABORT, 'stopped'); END"
    )


def test_an_unlink_cut_short_leaves_the_link_and_the_group(path):
    db = linked(path)
    add(db, 3, 4, 5)  # five listings show the picture now: it is a placeholder
    refuse_regrouping(db)
    with pytest.raises(sqlite3.IntegrityError):
        twins.unlink_placeholders(db)
    assert links(db) == [(1, 2, "photo")] and group(db)[2] == 1
    db.run("DROP TRIGGER stopped")
    for _ in range(2):
        db = open_db(path)
        assert links(db) == [(1, 2, "photo")]
    assert twins.unlink_placeholders(db) == 1
    assert not links(db) and set(group(db).values()) == {None}


def test_a_link_cut_short_is_not_recorded(path):
    db = open_db(path)
    add(db, 1, 2)
    refuse_regrouping(db)
    one, two = db.all("SELECT * FROM listings ORDER BY id")
    with pytest.raises(sqlite3.IntegrityError):
        twins.link(db, one, two, "photo", SAME)
    assert not links(db) and group(db) == {1: None, 2: None}


@pytest.mark.parametrize("before_seen", [False, True])
def test_a_group_left_by_an_earlier_interrupted_unlink_is_not_taken_as_confirmed(path, before_seen):
    db = linked(path)
    add(db, 3, 4, 5)
    if before_seen:
        # v0.33.0 already removed placeholder links, before the phone's New badge.
        db.run("ALTER TABLE listings DROP COLUMN seen")
    db.run("DELETE FROM twin_links")  # an earlier version stopped here, its link gone
    for _ in range(2):
        db = open_db(path)
        assert twins.unlink_placeholders(db) == 0
        assert not links(db) and set(group(db).values()) == {None}


def test_a_link_an_earlier_version_did_not_group_is_grouped_at_the_next_start(path):
    db = linked(path)
    db.run("UPDATE listings SET twin_of = NULL")
    assert group(open_db(path)) == {1: None, 2: 1}


def before_links(path):
    """A database from before the links were recorded, with a group of three."""
    db = open_db(path)
    add(db, 1, 2, 3, 4)
    db.run("UPDATE listings SET twin_of = 1 WHERE id IN (2, 3)")
    db.run("DROP TABLE twin_links")
    for column in ("seen", "photo_hash", "queued"):
        db.run(f"ALTER TABLE listings DROP COLUMN {column}")


def test_a_group_from_before_the_links_is_kept_as_confirmed_once(path):
    before_links(path)
    for _ in range(2):
        db = open_db(path)
        assert links(db) == [(1, 2, "model"), (1, 3, "model")]
        assert group(db) == {1: None, 2: 1, 3: 1, 4: None}


def test_an_upgrade_cut_short_still_keeps_the_groups_from_before_the_links(path, monkeypatch):
    before_links(path)
    with monkeypatch.context() as m:

        def stop(_c):
            raise RuntimeError("stopped")

        m.setattr(twins, "regroup", stop)
        with pytest.raises(RuntimeError):
            open_db(path)
    assert links(open_db(path)) == [(1, 2, "model"), (1, 3, "model")]
