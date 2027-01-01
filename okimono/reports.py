"""The Reports page's figures, as the sections ``fieldkit.reports`` draws and sends the phone.

A piece counts while it is kept: on the shelf or on order. A cancelled or refunded order is in
one tile and nothing else. Pounds are what was paid, which for an order may be a deposit. Nothing
here knows what a piece is worth now, and a listing's price is overwritten, so it has no history."""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import statistics
from typing import Any, Callable
from zoneinfo import ZoneInfo

from fieldkit import pages
from fieldkit import reports as fk

from . import collection, views

TOP = 10  # the most rows a ranking shows
POUNDS = [100, 200, 400, 800, 1600]  # each band double the last
BATCH = 200  # an ordinary read stores 100 listings at most: one with more caught up on a gap
WEEKS = 12  # how far back the weekly chart goes
SHOWN = "l.judged IS NOT NULL AND l.dropped = 0"  # SQL: a listing with a page
MONTH = re.compile(r"((?:19|20)\d\d)(-(0[1-9]|1[0-2]))?")  # a year, or a year and a month


def _pounds(value: float) -> str:
    return views.gbp(round(value))


def _paid(paid: float, priced: int, pieces: int) -> str:
    """A bar's words: the pounds and the pieces they were paid for, "2 of 3 pieces" when some
    have no price. Kept short: on a phone the longest leaves every bar of its chart the rest."""
    words = pages.count(pieces, "piece")
    if not priced:
        return f"No price · {words}"
    return f"{_pounds(paid)} · " + (words if priced == pieces else f"{priced} of {words}")


def _sums(
    kept: list[sqlite3.Row], key: Callable[[sqlite3.Row], str]
) -> dict[str, tuple[float, int, int]]:
    """Pounds paid, pieces with a price and pieces, for each value ``key`` gives; '' is left out.
    Added up by ``sum`` as the Paid tile is, so the same pieces never come to a pound apart."""
    prices: dict[str, list[float]] = {}
    pieces: dict[str, int] = {}
    for r in kept:
        name = key(r)
        if not name:
            continue
        pieces[name] = pieces.get(name, 0) + 1
        prices.setdefault(name, []).extend([] if r["gbp_paid"] is None else [r["gbp_paid"]])
    return {name: (sum(prices[name]), len(prices[name]), n) for name, n in pieces.items()}


def glance(every: list[sqlite3.Row], kept: list[sqlite3.Row]) -> dict[str, Any]:
    """The tiles: what was paid, a typical and the dearest piece, and the orders that fell through."""
    if not every:
        return fk.stats("Collection", [], empty="The collection has not been loaded yet.")
    paid = [r["gbp_paid"] for r in kept if r["gbp_paid"] is not None]
    shelf = [
        r["gbp_paid"]
        for r in kept
        if r["gbp_paid"] is not None and collection.group(r["state"]) == "have"
    ]
    typical: tuple[Any, ...] = ("Typical piece", None)
    dearest: tuple[Any, ...] = ("Dearest piece", None)
    if shelf:
        median = _pounds(statistics.median(shelf))
        typical = (typical[0], median, f"median of {len(shelf):,} on the shelf")
        dearest = (dearest[0], _pounds(max(shelf)), "on the shelf")
    return fk.stats(
        "Collection",
        [
            ("Paid", _pounds(sum(paid)), f"{len(paid):,} of {len(kept):,} pieces have a price"),
            typical,
            dearest,
            ("Cancelled or refunded", len(every) - len(kept), f"of {len(every):,} orders"),
        ],
        note="Pieces on the shelf or on order. Cancelled and refunded orders are left out of"
        " every figure but their own.",
    )


def by_year(kept: list[sqlite3.Row], tz: str) -> dict[str, Any]:
    """Pounds paid for the pieces bought in each year, in year order."""

    def year(r: sqlite3.Row) -> str:
        """The year of the day the Collection shows, or of a month alone ("2023-07"), which is
        no day; '' for anything else: the date is the file's own text."""
        try:
            day = pages.day(r["bought"], tz)
        except OverflowError:  # the calendar's last day, moved past it by its zone
            return ""
        partial = MONTH.fullmatch(r["bought"])
        y = day[-4:] if day != pages.UNKNOWN else partial[1] if partial else ""
        return y if y.isdecimal() else ""

    years = _sums(kept, year)
    covered = sum(priced for _, priced, _ in years.values())
    note = "Pounds paid for the pieces bought in each year."
    if covered < len(kept):
        note += (
            f" Covers {covered:,} of {len(kept):,} pieces: the ones with a price paid and a"
            " date bought."
        )
    return fk.bars(
        "Spend by year",
        [
            (y, round(paid), _paid(paid, priced, n))
            for y, (paid, priced, n) in sorted(years.items())
        ],
        note=note,
        empty="No piece has a date bought yet.",
    )


def spend(kept: list[sqlite3.Row], column: str, noun: str) -> dict[str, Any]:
    """Pounds paid per franchise, seller or maker, the most first, at most ``TOP`` of them."""
    named = {k: v for k, v in _sums(kept, lambda r: r[column]).items() if v[1]}
    ranked = sorted(named.items(), key=lambda kv: (-kv[1][0], kv[0]))[:TOP]
    covered = sum(priced for _, (_, priced, _) in ranked)
    cover = f"{covered:,} of {len(kept):,} pieces"
    if len(named) > TOP:
        note = (
            f"The {TOP} {noun}s with the most paid, of {len(named):,}. They cover {cover}:"
            " the ones with a price paid."
        )
    else:
        note = f"Covers {cover}: the ones with a {noun} set and a price paid."
    return fk.bars(
        f"Spend by {noun}",
        [(name, round(paid), _paid(paid, priced, n)) for name, (paid, priced, n) in ranked],
        note=note,
        empty=f"No piece has a {noun} and a price yet.",
    )


def per_piece(kept: list[sqlite3.Row]) -> dict[str, Any]:
    """How the prices of the pieces on the shelf are spread. An order may have only a deposit."""
    shelf = [r["gbp_paid"] for r in kept if collection.group(r["state"]) == "have"]
    prices = [p for p in shelf if p is not None]
    note = (
        f"Covers {len(prices):,} of {len(shelf):,} pieces on the shelf: the ones with a price"
        " paid. Pieces on order are left out, as a deposit is not a price."
    )
    return fk.bars(
        "Price per piece",
        [(band, n, pages.count(n, "piece")) for band, n in fk.bands(prices, POUNDS, money="£")],
        note=note,
        empty="No piece on the shelf has a price yet.",
    )


def shops(con: sqlite3.Connection) -> dict[str, Any]:
    """Each shop's listings, how many were picks, and how the statues among them were rated.
    Both are the statue's, so every shop listing it counts it: a pick when any shown listing of
    the statue is one, as its card has it (``twins.cards``), and rated as its earliest rated
    listing is (see ``votes``), whose row SQLite's MIN() picks."""
    statue = "COALESCE(l.twin_of, l.id)"
    rated = (
        f"SELECT v.rating, MIN(l.id), {statue} statue FROM votes v"
        f" JOIN listings l ON l.id = v.listing_id WHERE {SHOWN} AND v.rating != '' GROUP BY statue"
    )
    rows = con.execute(
        f"WITH cards AS (SELECT {statue} statue, MAX(l.liked) liked"  # nosec B608
        f" FROM listings l WHERE {SHOWN} GROUP BY statue), rated AS ({rated})"
        " SELECT l.source, COUNT(*) n,"
        f" COALESCE(SUM({SHOWN} AND c.liked >= 2), 0) picks,"
        f" COALESCE(SUM({SHOWN} AND r.rating = 'good'), 0) good,"
        f" COALESCE(SUM({SHOWN} AND r.rating = 'bad'), 0) bad"
        f" FROM listings l LEFT JOIN cards c ON c.statue = {statue}"
        f" LEFT JOIN rated r ON r.statue = {statue}"
        " GROUP BY l.source ORDER BY n DESC, l.source"
    ).fetchall()
    # the statues rated, which the columns add up to more than: one in two shops is in both rows
    said = con.execute(
        "SELECT COALESCE(SUM(rating = 'good'), 0) good, COALESCE(SUM(rating = 'bad'), 0) bad"
        f" FROM ({rated})"  # nosec B608
    ).fetchone()
    return fk.table(
        "Shop hit rate",
        ["Shop", "Listings", "Picks", "Good", "Bad"],
        [
            (
                r["source"],
                f"{r['n']:,}",
                f"{r['picks']:,} · {round(100 * r['picks'] / r['n'])}%",
                f"{r['good']:,}",
                f"{r['bad']:,}",
            )
            for r in rows
        ],
        note="Every listing read from each shop, hidden ones included; a statue two shops list"
        " counts for each. Picks are the listings judged worth a look, with their share of the"
        " shop's listings. Good and Bad are its listings of the statues rated:"
        f" {said['good']:,} good and {said['bad']:,} bad in all.",
        empty="No listings read yet.",
    )


def weekly(con: sqlite3.Connection, tz: str, now: dt.datetime) -> dict[str, Any]:
    """Listings first seen in each whole week. A shop's first read is what it already listed,
    not that many new listings, so it is left out."""
    new = (
        " FROM listings l JOIN seen_sources b ON b.source = l.source"
        " WHERE l.first_seen > b.baselined"
    )
    # The watch began with the first shop's first read. That stamp starts the weeks, and is in
    # none drawn: the week counting began is a part week.
    began = con.execute("SELECT MIN(baselined) at FROM seen_sources").fetchone()["at"]
    stamps = [r["first_seen"] for r in con.execute(f"SELECT l.first_seen{new}")]  # nosec B608
    one = fk.weekly(
        "New listings each week",
        [began, *stamps],
        noun="listing",
        weeks=WEEKS,
        tz=tz,
        now=now,
        note="Listings first seen in each whole week, Monday to Sunday, hidden ones included."
        " What a shop already listed when it was first read is left out, and so is the week in"
        " progress.",
        empty="No whole week of watching yet.",
    )
    points = one["panels"][0]["points"]
    if not points:
        return one

    def stamp(monday: str, weeks: int = 0) -> str:
        """The start of a week drawn, as the listings' stamps are written (UTC)."""
        day = dt.date.fromisoformat(monday) + dt.timedelta(weeks=weeks)
        at = dt.datetime.combine(day, dt.time(), ZoneInfo(tz)).astimezone(dt.timezone.utc)
        return at.strftime("%Y-%m-%d %H:%M:%S")

    # The largest single read of the weeks drawn, else of the week in progress: it is not
    # drawn yet, and the weeks the read caught up on are.
    most = con.execute(
        f"SELECT l.source, l.first_seen, COUNT(*) n{new} AND l.first_seen >= ?"  # nosec B608
        " GROUP BY l.source, l.first_seen HAVING n >= ?"
        " ORDER BY l.first_seen >= ?, n DESC LIMIT 1",
        (stamp(points[0]["at"]), BATCH, stamp(points[-1]["at"], 1)),
    ).fetchone()
    if not most:
        return one
    # The run history says whether it followed a gap: the sweeps that could not read the shop
    # since the last one that did. The sweep that made the read is not one of them: the last
    # begun before it, unless that one was over by then (a read made outside a sweep). An
    # interrupted sweep is marked over when it began, so it is taken as still going.
    reads = (
        "FROM run_sources s JOIN runs r ON r.id = s.run_id WHERE s.name = ?1 AND r.started <= ?2"
        " AND r.id NOT IN (SELECT id FROM (SELECT id, finished, status FROM runs"
        " WHERE started <= ?2 ORDER BY started DESC, id DESC LIMIT 1)"
        " WHERE status = 'interrupted' OR finished IS NULL OR finished >= ?2)"
    )
    missed = con.execute(
        f"SELECT COUNT(*) n {reads} AND s.error IS NOT NULL AND r.started > COALESCE("  # nosec B608
        f"(SELECT MAX(r.started) {reads} AND s.error IS NULL), '')",
        (most["source"], most["first_seen"]),
    ).fetchone()["n"]
    one["note"] += (
        f" {most['n']:,} came in one read of {most['source']} on"
        f" {pages.day(most['first_seen'], tz)}"
    ) + (
        f", after {pages.count(missed, 'sweep')} that could not read it: what the shop listed"
        " meanwhile is all counted on that day."
        if missed
        else ", which lifts its week."
    )
    return one


def build(
    con: sqlite3.Connection, tz: str = "UTC", now: dt.datetime | None = None
) -> list[dict[str, Any]]:
    """Every section, the most telling first, all read on ``con`` so they are of one moment.
    ``now`` is for a test that must not hang on the clock."""
    now = now or dt.datetime.now(dt.timezone.utc)
    every = con.execute(
        "SELECT maker, vendor, franchise, state, bought, gbp_paid FROM collection"
    ).fetchall()
    kept = [r for r in every if collection.group(r["state"]) != "closed"]
    return [
        glance(every, kept),
        by_year(kept, tz),
        spend(kept, "franchise", "franchise"),
        spend(kept, "vendor", "seller"),
        spend(kept, "maker", "maker"),
        per_piece(kept),
        shops(con),
        weekly(con, tz, now),
    ]
