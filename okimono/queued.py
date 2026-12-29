"""The stored listings still owed a verdict or a mail, taken up a bounded number per sweep.

They wait in one queue: the longest waiting first, by ``listings.queued``, or by when the
listing was first seen while that is NULL (first, at the same second). A listing taken up and
not settled goes to the back, so one that cannot be settled does not keep those behind it
waiting.
"""

from __future__ import annotations

import datetime as dt
import json
from itertools import batched
from typing import Iterable, Sequence

from fieldkit import collect, runs
from fieldkit.db import DB

from .names import stored_item

# A listing that has waited this long is asked about before what matches the likes.
LONG_DAYS = 7
# Ids named in one statement: SQLite may allow as few as 999 parameters.
GROUP = 500


def _first(rows: Iterable, showing: set[str], most: int) -> list[collect.Item]:
    return [stored_item(r) for r in rows if r["key"] not in showing][: max(0, most)]


def pending(db: DB, source: str, showing: set[str], most: int) -> list[collect.Item]:
    """Up to ``most`` listings still owed a verdict or a mail that the shop no longer shows on
    the page read: held over a cap, unanswered, or in a mail that failed, and since pushed
    off it."""
    # At most len(showing) of the rows are left out again, so the limit always finds enough.
    rows = db.all(
        "SELECT * FROM listings l WHERE l.source = ? AND NOT EXISTS (SELECT 1 FROM seen x"
        " WHERE x.source = l.source AND x.key = l.key)"
        " ORDER BY COALESCE(l.queued, l.first_seen), l.queued IS NOT NULL, l.id LIMIT ?",
        source,
        max(0, most) + len(showing),
    )
    return _first(rows, showing, most)


def unseen(db: DB, source: str) -> int:
    """How many of the shop's stored listings are still owed a verdict or a mail."""
    found = db.one(
        "SELECT COUNT(*) n FROM listings l WHERE l.source = ? AND NOT EXISTS (SELECT 1 FROM seen x"
        " WHERE x.source = l.source AND x.key = l.key)",
        source,
    )
    return found["n"] if found else 0


def unjudged(db: DB, source: str, showing: set[str], most: int) -> list[collect.Item]:
    """Up to ``most`` listings the shop renamed, whose new verdict has not come, and which it no
    longer shows on the page read: without these the recheck would never be made."""
    rows = db.all(
        "SELECT * FROM listings WHERE source = ? AND judged IS NULL AND judged_as != ''"
        " AND dropped = 0 ORDER BY COALESCE(queued, first_seen), queued IS NOT NULL, id LIMIT ?",
        source,
        max(0, most) + len(showing),
    )
    return _first(rows, showing, most)


def longest(rows: list[dict], cap: int) -> list[tuple[str, str]]:
    """The (shop, key) pairs to ask about first, the longest waiting first. None while ``cap``
    covers every row; over it, those that waited ``LONG_DAYS``, for up to half of the calls
    (rounded up, so the only one at a cap of 1)."""
    if len(rows) <= cap:
        return []
    due = (runs.parse(runs.now()) - dt.timedelta(days=LONG_DAYS)).strftime(runs.FORMAT)
    late = sorted(
        (since, r["queued"] is not None, r["id"], r["source"], r["key"])
        for r in rows
        if not r["dropped"] and (since := r["queued"] or r["first_seen"]) <= due
    )
    return [row[-2:] for row in late[: (max(0, cap) + 1) // 2]]


def place(first: Sequence[tuple[str, str]], i: collect.Item) -> int:
    """Where a listing comes in ``first``; after all of it when it is not there."""
    pair = (i.source, i.key)
    return first.index(pair) if pair in first else len(first)


def requeue(db: DB, pairs: Iterable[tuple[str, str]]) -> None:
    """Put these (shop, key) pairs at the back of the queue."""
    stamp = runs.now()
    with db.tx() as c:
        c.executemany(
            "UPDATE listings SET queued = ? WHERE source = ? AND key = ?",
            [(stamp, source, key) for source, key in pairs],
        )


def announced(db: DB, ids: Sequence[int], stamp: str, record: tuple[str, dict]) -> None:
    """Take the listings a mail carried off the queue, and keep ``record`` (the mail, by its
    ``kv`` key), all in one transaction: a stop in between marks none of them."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        for group in batched(ids, GROUP):
            marks = ",".join("?" * len(group))
            # It went, so it is not news again, though it was held or its own shop was not read.
            # A shop not read for the first time yet keeps its baseline to come.
            c.execute(
                "INSERT OR IGNORE INTO seen (source, key, first_seen)"
                " SELECT l.source, l.key, ? FROM listings l"
                f" JOIN seen_sources b ON b.source = l.source WHERE l.id IN ({marks})",
                (stamp, *group),
            )
            # A shop of the statue mailed before keeps the date it was first mailed.
            c.execute(
                f"UPDATE listings SET mailed = ? WHERE mailed IS NULL AND id IN ({marks})",
                (stamp, *group),
            )
        c.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (record[0], json.dumps(record[1])),
        )
