"""Luke's own rating of a listing: good, or bad, with why when he says. The pages and the phone write it
here, and the judge is shown the latest as examples of his taste."""

from __future__ import annotations

import json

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
    if rating not in verdict.values(maybe=True):
        raise ValueError("A rating is good, maybe or bad.")
    if set(reasons) - set(REASONS):
        raise ValueError("That is not a reason Okimono knows.")
    kept = json.dumps([k for k in REASONS if k in reasons] if rating == "bad" else [])
    # a listing never rated has no row yet, and reads as version 0 (``rev``); its row's
    # version starts from the clock
    if seen == 0 and not db.one("SELECT 1 FROM votes WHERE listing_id = ?", listing_id):
        seen = None
    db.run(
        "INSERT OR IGNORE INTO votes (listing_id, at, name, rev)"
        " SELECT id, ?, name, CAST(strftime('%s', 'now') AS INTEGER) FROM listings WHERE id = ?",
        runs.now(),
        listing_id,
    )
    done = verdict.put(db, "votes", listing_id, rating, seen, maybe=True, **STORE)
    if done:
        # only while the rating is as that write left it, and a change of reasons is a
        # change: an Undo made before it is then stale
        db.run(
            "UPDATE votes SET rev = rev + (reasons != ?), reasons = ?,"
            " at = CASE WHEN reasons != ? THEN datetime('now') ELSE at END,"
            " name = COALESCE((SELECT name FROM listings WHERE id = votes.listing_id), name)"
            " WHERE listing_id = ? AND rev = ?",
            kept,
            kept,
            kept,
            listing_id,
            done[1],
        )
        return done[0], rev(db, listing_id)
    return done


def clear(db: DB, listing_id: int, seen: int | None = None) -> tuple[str, int] | None:
    """Take the rating away; the row stays, unrated, so its version goes on counting."""
    done = verdict.put(db, "votes", listing_id, "", seen, **STORE)
    if done:
        db.run(
            "UPDATE votes SET reasons = '[]' WHERE listing_id = ? AND rev = ?", listing_id, done[1]
        )
    return done


def rev(db: DB, listing_id: int) -> int:
    """The version of the listing's rating; 0 when it was never rated."""
    row = db.one("SELECT rev FROM votes WHERE listing_id = ?", listing_id)
    return int(row["rev"]) if row else 0


def click(db: DB, listing_id: int, value: str) -> None:
    """A press on the page's buttons, ``good`` or ``bad:<reason>``: pressing what is set
    clears it, and a bad reason is added or taken away, the last one taking the rating."""
    now = of(db, [listing_id]).get(listing_id) or {"rating": "", "reasons": []}
    rating, _, reason = value.partition(":")
    if rating == "good" and not reason:
        if now["rating"] == "good":
            clear(db, listing_id)
        else:
            put(db, listing_id, "good")
    elif rating == "bad" and reason in REASONS:
        had = now["reasons"] if now["rating"] == "bad" else []
        reasons = [k for k in had if k != reason] if reason in had else had + [reason]
        if reasons:
            put(db, listing_id, "bad", reasons)
        else:
            clear(db, listing_id)
    else:
        raise ValueError("That is not a rating.")


def for_prompt(db: DB) -> list[dict]:
    """The latest ratings as the judge reads them, newest first, each under the name the
    listing had when it was rated."""
    rows = db.all(
        "SELECT v.name, l.source, v.rating, v.reasons FROM votes v"
        " JOIN listings l ON l.id = v.listing_id WHERE v.rating IN ('good', 'bad') ORDER BY v.at DESC, v.listing_id DESC LIMIT ?",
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
