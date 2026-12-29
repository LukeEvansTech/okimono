"""The app's schema. The run ledger, the seen-before store, the model answer cache and the
pieces' photos come from fieldkit."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fieldkit import llm_cache, photos, runs, seen
from fieldkit.db import DB, add_column, columns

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

TWIN_LINKS = """
-- Each time two listings were found to be the same statue: which pair, how ('photo' or
-- 'model') and, for a photo, the fingerprint that matched. listings.twin_of is worked out
-- from these.
CREATE TABLE twin_links (
    a INTEGER NOT NULL,
    b INTEGER NOT NULL,
    how TEXT NOT NULL,
    photo_hash TEXT NOT NULL DEFAULT '',
    made TEXT NOT NULL,
    PRIMARY KEY (a, b)
);
"""

# What began the last try of a photo link, before the tries were counted, as a count.
TRIED = {"load": 1, "start": 2}

SCHEMA = runs.SCHEMA + seen.SCHEMA + llm_cache.SCHEMA + photos.SCHEMA + """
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
    kept or none (``atomic_migrate``): a start cut short is taken up whole by the next one, so
    nothing here may begin or end a transaction."""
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
    add_column(c, "listings", "seen", "TEXT")
    # A hex difference hash of the stored photo; NULL until computed, '' for no usable photo.
    add_column(c, "listings", "photo_hash", "TEXT")
    # When the listing last went to the back of the queue for a verdict or a mail (UTC); NULL
    # for one that has waited since it was first seen.
    add_column(c, "listings", "queued", "TEXT")
    # The table itself marks the conversion. Create and fill it in the same transaction:
    # an empty table can mean the last photo link was removed before regrouping.
    if c.execute("PRAGMA table_info(twin_links)").fetchone() is None:
        c.execute(TWIN_LINKS)
        c.execute(
            "INSERT INTO twin_links (a, b, how, photo_hash, made)"
            " SELECT twin_of, id, 'model', '', first_seen FROM listings WHERE twin_of IS NOT NULL"
        )
    twins.regroup(c)  # finishes a change of links an earlier version was stopped in
    # Tries of a photo link, kept in a column of their own before fieldkit's photos counted them
    # in ``fetched``. The column says what began the last try, not how many there were: a start
    # mostly came after the load that failed, so it counts as two and leaves one.
    if "attempt" in columns(c, "piece_photos"):
        for why, tries in TRIED.items():
            c.execute(
                "UPDATE piece_photos SET fetched = ? || url"
                " WHERE attempt = ? AND url != '' AND fetched != url",
                (f"try {tries}: ", why),
            )
        c.execute("ALTER TABLE piece_photos DROP COLUMN attempt")
    # And before that, in one value.
    old = c.execute("SELECT value FROM kv WHERE key = 'photo_tries'").fetchone()
    if old:
        c.executemany(
            "UPDATE piece_photos SET fetched = ? || url"
            " WHERE id = ? AND url = ? AND fetched != url",
            [(f"try {TRIED[why]}: ", key, url) for key, (url, why) in json.loads(old[0]).items()],
        )
        c.execute("DELETE FROM kv WHERE key = 'photo_tries'")


def open_db(path: Path) -> DB:
    db = DB(path, SCHEMA, migrate, atomic_migrate=True)
    with runs.only(db):  # marks a sweep a restart cut off, unless one is alive right now
        pass
    return db
