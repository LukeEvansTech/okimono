"""Luke's own rating of a listing: good, or bad, with why when he says. The pages and the phone write it
here, and the judge is shown the latest as examples of his taste."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from time import time
from typing import NamedTuple

from fieldkit import runs, verdict
from fieldkit.db import DB

# Why a listing is bad, in the order shown: the stored key and the words on its button.
REASONS = {
    "character": "Not a character I collect",
    "franchise": "Not a franchise I collect",
    "style": "Not a style I like",
    "price": "Too expensive",
    "size": "Wrong size or scale",
    "owned": "Already have it",
    "other": "Other",
}
# How many of the latest ratings the judge is shown.
PROMPT_CAP = 40


def shown(db: DB, listing_id: int) -> bool:
    """Whether the listing has a page: only what is shown can be rated."""
    return (
        db.one(
            "SELECT 1 FROM listings WHERE id = ? AND judged IS NOT NULL AND dropped = 0",
            listing_id,
        )
        is not None
    )


def of(db: DB, ids: list[int]) -> dict[int, dict]:
    """The ratings of these listings, by listing id."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {
        r["listing_id"]: {
            "rating": r["rating"],
            "reasons": json.loads(r["reasons"]),
            "word": word(r["rating"], json.loads(r["reasons"])),
        }
        for r in db.all(
            f"SELECT * FROM votes WHERE rating IS NOT NULL AND listing_id IN ({marks})", *ids
        )
    }


def word(rating: str, reasons: list[str]) -> str:
    """The rating as shown: "Good", or "Bad: Too expensive"."""
    why = ", ".join(REASONS[k] for k in reasons if k in REASONS)
    said = verdict.WORDS[rating][0]
    return f"{said}: {why}" if why else said


# The table's columns, as fieldkit's verdict store is told them.
STORE = {"value": "rating", "version": "rev", "when": "at", "id": "listing_id"}


def put(
    db: DB,
    listing_id: int,
    rating: str,
    reasons: list[str] | tuple[str, ...] = (),
    seen: int | None = None,
) -> tuple[str, int] | None:
    """Set the rating through fieldkit's verdict store: what it replaced and the version it
    left, or None for no such listing. Bad may say why or not (a swipe on the phone does
    not); good carries no reason. With ``seen``, ``verdict.Stale`` when it changed since."""
    if not rating:
        raise ValueError("A rating is good or bad.")
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        return _write(c, listing_id, rating, reasons, seen)


def _write(c, listing_id, rating, reasons=(), seen=None):
    if rating not in ("good", "bad", ""):
        raise ValueError("A rating is good or bad.")
    if set(reasons) - set(REASONS):
        raise ValueError("That is not a reason Okimono knows.")
    kept = json.dumps([k for k in REASONS if k in reasons] if rating == "bad" else [])
    if rating:
        new = c.execute(
            "INSERT OR IGNORE INTO votes (listing_id, at, name, rev)"
            " SELECT id, ?, name, ? FROM listings WHERE id = ?",
            (runs.now(), int(time()), listing_id),
        )
        if new.rowcount:
            if seen not in (None, 0):
                raise verdict.Stale(0)
            seen = None

    def update(connection, was, _now):
        changed = (
            connection.execute(
                "UPDATE votes SET reasons = ? WHERE listing_id = ? AND reasons != ?",
                (kept, listing_id, kept),
            ).rowcount
            > 0
        )
        if rating and (was != rating or changed):
            connection.execute(
                "UPDATE votes SET name = COALESCE((SELECT name FROM listings"
                " WHERE id = votes.listing_id), name) WHERE listing_id = ?",
                (listing_id,),
            )
        return changed

    return verdict.put(c, "votes", listing_id, rating, seen, also=update, **STORE)


def clear(db: DB, listing_id: int, seen: int | None = None) -> tuple[str, int] | None:
    """Take the rating away; the row stays, unrated, so its version goes on counting."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        return _write(c, listing_id, "", seen=seen)


def rev(db: DB, listing_id: int) -> int:
    """The version of the listing's rating; 0 when it was never rated."""
    row = db.one("SELECT rev FROM votes WHERE listing_id = ?", listing_id)
    return int(row["rev"]) if row else 0


class Group(NamedTuple):
    held: int
    vote: dict | None
    version: int
    rated: list[dict]  # every shop's own rating, the holder's first

    def answer(self) -> dict:
        return {"vote": self.vote, "vote_version": self.version}


def group(c: sqlite3.Connection, listing_id: int) -> Group | None:
    """Read the displayed rating and all revisions that clearing it would affect together."""
    return groups(c, [listing_id]).get(listing_id)


def groups(c: sqlite3.Connection, ids: list[int]) -> dict[int, Group]:
    """Fetch a page of statues and their displayed ratings in one read."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = c.execute(
        "SELECT l.id, coalesce(l.twin_of,l.id) AS statue, v.rating, v.reasons,"
        " coalesce(v.rev, 0) AS rev FROM listings AS l"
        " LEFT JOIN votes AS v ON v.listing_id = l.id"
        " WHERE l.judged IS NOT NULL AND l.dropped = 0 AND coalesce(l.twin_of,l.id)"
        f" IN (SELECT coalesce(twin_of,id) FROM listings WHERE id IN ({marks}))"
        " ORDER BY l.id",
        ids,
    )
    members: dict[int, list] = {}
    for row in rows:
        members.setdefault(row["statue"], []).append(row)
    wanted = set(ids)
    return {
        r["id"]: _group(r["id"], shops)
        for shops in members.values()
        for r in shops
        if r["id"] in wanted
    }


def _group(listing_id: int, rows: list) -> Group:
    # A second shop's rating might change while the holder stays the same. Include the
    # members and all their revisions, including those of cleared ratings.
    version = rows[0]["rev"]
    if len(rows) > 1:
        members = [(r["id"], r["rev"]) for r in rows]
        version = int(hashlib.sha256(json.dumps(members).encode()).hexdigest()[:13], 16)
    rated = [r for r in rows if r["rating"]]
    if not rated:
        return Group(listing_id, None, version, [])
    first = rated[0]
    rating, reasons = first["rating"], json.loads(first["reasons"])
    vote = {"rating": rating, "reasons": reasons, "word": word(rating, reasons)}
    kept = [
        {"id": r["id"], "rating": r["rating"], "reasons": json.loads(r["reasons"])} for r in rated
    ]
    return Group(first["id"], vote, version, kept)


def _toggle(vote: dict | None, value: str) -> tuple[str, list[str]]:
    rating, _, reason = value.partition(":")
    if rating == "good" and not reason:
        return ("" if vote and vote["rating"] == "good" else "good"), []
    if rating == "bad" and not reason:  # the viewer's Bad gives no reason; again clears it
        return ("" if vote and vote["rating"] == "bad" else "bad"), []
    if rating == "bad" and reason in REASONS:
        had = vote["reasons"] if vote else []
        reasons = [k for k in had if k != reason] if reason in had else had + [reason]
        return ("bad" if reasons else ""), reasons
    raise ValueError("That is not a rating.")


# What a change replaced, kept under the version it left: that names the shops and their
# revisions, so any later change to one of them ends the Undo.
_REPLACED = "votes_replaced:"


def _same(vote: dict, rating: str, reasons: tuple | list) -> bool:
    return vote["rating"] == rating and set(vote["reasons"]) == set(reasons)


def change(
    db: DB,
    listing_id: int,
    rating: str,
    seen: int | None,
    reasons: tuple | list = (),
    *,
    toggle: bool = False,
) -> tuple[Group, Group] | None:
    """Compare, change and settle a statue's votes under one write lock. Setting back what the
    last change replaced, with the version it left, is its Undo: every shop's rating returns."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        before = group(c, listing_id)
        if before is None:
            return None
        if seen is not None and seen != before.version:
            raise verdict.Stale(before.version)
        if toggle:
            rating, reasons = _toggle(before.vote, rating)
        if before.vote and _same(before.vote, rating, reasons):
            return before, before
        last = c.execute("SELECT value FROM kv WHERE key = ?", (_REPLACED + str(before.version),))
        replaced = json.loads((last.fetchone() or ["[]"])[0])
        if replaced and _same(replaced[0], rating, reasons):
            for r in replaced:
                _write(c, r["id"], r["rating"], r["reasons"])
        else:
            _write(c, before.held, rating, reasons)
            for r in before.rated[1:]:
                _write(c, r["id"], "")
        after = group(c, listing_id)
        if after is None:
            raise RuntimeError("Listing disappeared during a rating")
        # An Undo sends back one rating and the listing it was pressed on: not enough when two
        # shops had one, or when the rating was another shop's.
        if before.rated and (len(before.rated) > 1 or before.held != listing_id):
            c.execute(
                "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
                (_REPLACED + str(after.version), json.dumps(before.rated)),
            )
        return before, after


def for_prompt(db: DB) -> list[dict]:
    """The latest ratings as the judge reads them, newest first, each under the name the
    listing had when it was rated."""
    rows = db.all(
        "SELECT v.name, l.source, v.rating, v.reasons FROM votes v"
        " JOIN listings l ON l.id = v.listing_id WHERE v.rating IS NOT NULL ORDER BY v.at DESC, v.listing_id DESC LIMIT ?",
        PROMPT_CAP,
    )
    return [
        {"name": r["name"], "shop": r["source"], "rating": r["rating"]}
        | (
            {"why": [REASONS[k] for k in json.loads(r["reasons"]) if k in REASONS]}
            if r["rating"] == "bad"
            else {}
        )
        for r in rows
    ]
