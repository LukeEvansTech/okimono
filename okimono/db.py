"""The app's schema. The run ledger, the seen-before store and the model answer cache come
from fieldkit."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fieldkit import llm_cache, runs, seen
from fieldkit.db import DB, add_column

from . import twins

# Luke's own rating of a listing, 'good' or 'bad' (NULL once cleared); reasons is a JSON list
# of votes.REASONS keys, empty unless bad. Kept by the listing shown when it was rated. rev
# counts its changes (fieldkit.verdict), a new row starting from the clock.
VOTES = """
CREATE TABLE IF NOT EXISTS votes (
    listing_id INTEGER PRIMARY KEY,
    rating TEXT,
    reasons TEXT NOT NULL DEFAULT '[]',
    at TEXT NOT NULL,
    -- The listing's name when it was rated: what the judge is shown, whatever a shop renames
    -- it to later.
    name TEXT NOT NULL DEFAULT '',
    rev INTEGER NOT NULL DEFAULT 0
);
"""

SCHEMA = runs.SCHEMA + seen.SCHEMA + llm_cache.SCHEMA + """
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    price TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    -- NULL until the model has answered; a listing is shown only once it has.
    liked INTEGER,
    dropped INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    judged TEXT,
    -- The title and tags the verdict was given for; a renamed listing is judged again.
    judged_as TEXT NOT NULL DEFAULT '',
    mailed TEXT,
    photo TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    UNIQUE (source, key)
);
-- Each time two listings were found to be the same statue: which pair, how ('photo' or
-- 'model') and, for a photo, the fingerprint that matched. listings.twin_of is worked out
-- from these.
CREATE TABLE IF NOT EXISTS twin_links (
    a INTEGER NOT NULL,
    b INTEGER NOT NULL,
    how TEXT NOT NULL,
    photo_hash TEXT NOT NULL DEFAULT '',
    made TEXT NOT NULL,
    PRIMARY KEY (a, b)
);
-- A piece's photo, kept apart from the collection so reloading the records keeps it.
CREATE TABLE IF NOT EXISTS piece_photos (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL DEFAULT '',
    photo TEXT NOT NULL DEFAULT '',
    -- The link the photo was fetched from; a link that differs is still owed a fetch.
    fetched TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS collection (
    id TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    maker TEXT NOT NULL DEFAULT '',
    vendor TEXT NOT NULL DEFAULT '',
    order_ref TEXT NOT NULL DEFAULT '',
    bought TEXT NOT NULL DEFAULT '',
    gbp_paid REAL,
    currency TEXT NOT NULL DEFAULT '',
    amount REAL,
    seller_status TEXT NOT NULL DEFAULT '',
    franchise TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    delivered INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '[]',
    parcels TEXT NOT NULL DEFAULT '[]'
);
""" + VOTES


def migrate(c: sqlite3.Connection) -> None:
    """Columns added after the first release go here, one ``add_column`` each. All of it is
    kept or none: a start cut short is taken up whole by the next one."""
    if not c.in_transaction:
        c.execute("BEGIN IMMEDIATE")
    # votes from before it had rev: rating could not be NULL there, so the table is made
    # again and every row carried over as it was, its rev starting from when it was rated.
    if "rev" not in [r[1] for r in c.execute("PRAGMA table_info(votes)")]:
        c.execute("ALTER TABLE votes RENAME TO votes_before_rev")
        c.execute(VOTES)
        c.execute(
            "INSERT INTO votes (listing_id, rating, reasons, at, name, rev)"
            " SELECT listing_id, rating, reasons, at, name,"
            " COALESCE(CAST(strftime('%s', at) AS INTEGER), 0) FROM votes_before_rev"
        )
        c.execute("DROP TABLE votes_before_rev")
    # NULL predates full name checks. An empty string means the shop gave the whole name.
    add_column(c, "listings", "name_check", "TEXT")
    # The id of the first listing of the statue this one shares with another shop; NULL when
    # alone. A head has NULL and is named by the others.
    add_column(c, "listings", "twin_of", "INTEGER")
    # When the phone first showed the listing on New (UTC); NULL until it has.
    before_links = add_column(c, "listings", "seen", "TEXT")
    # A hex difference hash of the stored photo; NULL until computed, '' for no usable photo.
    add_column(c, "listings", "photo_hash", "TEXT")
    # When the listing last went to the back of the queue for a verdict or a mail (UTC); NULL
    # for one that has waited since it was first seen.
    add_column(c, "listings", "queued", "TEXT")
    # A group made before the links were recorded: each member's pair with its head is kept,
    # as confirmed. Once only, and ``seen`` marks it done: every version that adds that column
    # records links, so in a database that has it a group with no link is what an interrupted
    # unlink left behind.
    if before_links:
        c.execute(
            "INSERT OR IGNORE INTO twin_links (a, b, how, photo_hash, made)"
            " SELECT twin_of, id, 'model', '', first_seen FROM listings WHERE twin_of IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM twin_links t WHERE t.a = listings.id"
            " OR t.b = listings.id)"
        )
    twins.regroup(c)  # finishes a change of links an earlier version was stopped in
    if add_column(c, "piece_photos", "attempt", "TEXT NOT NULL DEFAULT ''"):
        # Carry over pending downloads, including a start interrupted during a fetch.
        old = c.execute("SELECT value FROM kv WHERE key = 'photo_tries'").fetchone()
        if old:
            c.executemany(
                "UPDATE piece_photos SET attempt = ? WHERE id = ? AND url = ? AND fetched != url",
                [(why, key, url) for key, (url, why) in json.loads(old[0]).items()],
            )
            c.execute("DELETE FROM kv WHERE key = 'photo_tries'")


def open_db(path: Path) -> DB:
    db = DB(path, SCHEMA, migrate)
    with runs.only(db):  # marks a sweep a restart cut off, unless one is alive right now
        pass
    return db
