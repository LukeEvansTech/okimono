"""What the pages show, read and worded once: the pages and the phone's JSON both take it from
here, so the two never say different things."""

from __future__ import annotations

import json

from fieldkit import pages
from fieldkit.db import DB
from fieldkit.llm import LLM

from . import collection, sweep, twins, votes
from .config import Settings

FACT_LABELS = {
    "scale": "Scale",
    "size": "Size",
    "edition": "Edition",
    "material": "Material",
    "studio": "Studio",
    "deposit": "Deposit",
    "balance": "Balance",
    "release": "Release",
}
# The two parts of New, in the order they are shown.
NEW_GROUPS = {"picks": "For you", "other": "Other new listings"}
NO_PHOTOS = (
    "The shop's photos could not be fetched, or have not been checked yet. Opening this page"
    " tries again, a few times."
)


def gbp(value: float | None) -> str:
    if value is None:
        return "–"
    return f"£{value:,.0f}" if value == int(value) else f"£{value:,.2f}"


def price(text: str) -> str:
    return text or "No price shown"


def web_link(url: str) -> str:
    """A shop's link, or '' for anything that is not a web address."""
    return url if url.startswith(("https://", "http://")) else ""


def maker_line(i: dict) -> str:
    return " · ".join(x for x in (i["maker"], i["franchise"]) if x) or "No maker or franchise set"


def seller(i: dict) -> str:
    return i["vendor"] or "Seller not known"


def bought(i: dict, tz: str = "UTC") -> str:
    return pages.day(i["bought"], tz) if i["bought"] else "No date"


def state_word(state: str) -> str:
    """A piece's stored state as shown: the dataset's words, with a capital."""
    return state[:1].upper() + state[1:]


def parcel_line(p: dict) -> str:
    parts = [str(p.get("name", "")), str(p.get("carrier", ""))]
    parts.append("delivered" if p.get("delivered") else "not delivered")
    if p.get("last"):
        parts.append(str(p["last"]))
    return " · ".join(parts)


def _cards(db: DB, rows: list) -> dict[str, list[dict]]:
    """These listings as cards, one per statue with Luke's rating of it, in New's two parts.
    A statue he rated bad is left out: rating it bad is how he puts it away. Its own page
    still opens, and clearing the rating brings it back."""
    cards = twins.cards(db, [dict(r) for r in rows])
    with db.tx() as c:
        rated = votes.groups(c, [r["id"] for r in cards])
    cards = [r | rated[r["id"]].answer() for r in cards if r["id"] in rated]
    cards = [r for r in cards if (r["vote"] or {}).get("rating") != "bad"]
    return {
        "picks": [r for r in cards if (r["liked"] or 0) >= 2],
        "other": [r for r in cards if (r["liked"] or 0) < 2],
    }


def unseen(card: dict) -> bool:
    """Not looked at on the phone yet: no listing of the statue was, and it carries no rating."""
    return card["vote"] is None and not any(m["seen"] for m in card["shops"])


SHOWN = "SELECT * FROM listings WHERE judged IS NOT NULL AND dropped = 0"
NEWEST = " ORDER BY first_seen DESC, liked DESC, name"
# How many of the newest listings New holds.
NEW_LIMIT = 300


def hidden(db: DB) -> list[dict]:
    """Only names and shops. The rejected gallery is never served. A Bad rating
    belongs to the statue, so offer its current holder and revision just once."""
    with db.tx() as c:
        c.execute("BEGIN")
        rows = c.execute(
            "SELECT l.* FROM listings l LEFT JOIN votes v ON v.listing_id = l.id"
            " WHERE l.judged IS NOT NULL AND ((l.dropped = 1 AND l.reason = ?)"
            " OR (l.dropped = 0 AND v.rating = 'bad'))"
            " ORDER BY l.dropped DESC, v.at DESC, l.first_seen DESC, l.id DESC",
            (sweep.PAGE_DROP,),
        ).fetchall()
        groups = votes.groups(c, [r["id"] for r in rows if not r["dropped"]])
    result = []
    for r in rows:
        item = {key: r[key] for key in ("id", "name", "source")}
        if r["dropped"]:
            if sweep.restorable(dict(r)):
                result.append(
                    item | {"reason": "Hidden after the photo check", "vote_version": None}
                )
        else:
            group = groups[r["id"]]
            if group.held == r["id"] and group.vote and group.vote["rating"] == "bad":
                result.append(item | {"reason": group.vote["word"], "vote_version": group.version})
    return result


def card_words(card: dict) -> str:
    """What a card is searched by: every shop's name for the statue, the shops and the reasons."""
    return " ".join(f"{m['name']} {m['source']} {m['reason']}" for m in card["shops"])


# A statue's listings are matched together, as its card shows them together.
FOUND = (
    " AND COALESCE(twin_of, id) IN (SELECT COALESCE(twin_of, id) FROM listings"
    " WHERE judged IS NOT NULL AND dropped = 0 GROUP BY COALESCE(twin_of, id)"
    " HAVING found(?, group_concat(name || ' ' || source || ' ' || reason, ' ')))"
)


# Not a statue put away: the rating shown for one is its earliest rated listing's (see votes),
# whose row SQLite's MIN() picks. Left out before the LIMIT, so what is put away takes no place.
KEPT = (
    " AND COALESCE(twin_of, id) NOT IN (SELECT statue FROM (SELECT v.rating, MIN(m.id),"
    " COALESCE(m.twin_of, m.id) statue FROM votes v JOIN listings m ON m.id = v.listing_id"
    " WHERE m.judged IS NOT NULL AND m.dropped = 0 AND v.rating != '' GROUP BY statue)"
    " WHERE rating = 'bad')"
)


def new_cards(db: DB, q: str = "") -> dict[str, list[dict]]:
    """New's cards, one per statue, split into its two parts. A search looks past the newest."""
    if q.strip():
        return _cards(db, db.all(f"{SHOWN}{KEPT}{FOUND}{NEWEST} LIMIT ?", q, NEW_LIMIT))
    return _cards(db, db.all(f"{SHOWN}{KEPT}{NEWEST} LIMIT ?", NEW_LIMIT))


def last_mail_cards(db: DB) -> dict:
    """The last mail's listings as New shows them, there to be rated: when it was made, and
    its cards in New's two parts. Read by the mail's own ids, so a mail of older listings
    (a backlog) is whole."""
    m = db.get(sweep.LAST_MAIL, None) or {}
    ids = list(m.get("ids", []))
    marks = ",".join("?" * len(ids))
    rows = db.all(f"{SHOWN} AND id IN ({marks}){NEWEST}", *ids) if ids else []
    # In the order the mail listed them: a statue stands where its first listing there did.
    at = {i: n for n, i in reversed(list(enumerate(ids)))}

    def place(card: dict) -> int:
        return min(at.get(x["id"], len(ids)) for x in card["shops"])

    parts = {k: sorted(v, key=place) for k, v in _cards(db, rows).items()}
    return {"at": m.get("at")} | parts


def waiting(db: DB) -> int:
    """Listings on record from a baseline, not judged."""
    return int(db.one("SELECT COUNT(*) n FROM listings WHERE judged IS NULL")["n"])


def listing(db: DB, s: Settings, listing_id: int, wait: bool = True) -> dict | None:
    """One listing's page, or None when it has none. Opening it may read the shop's page (see
    ``sweep.fill_detail``), which takes a while; with ``wait`` off it shows what is stored."""
    r = db.one("SELECT * FROM listings WHERE id = ?", listing_id)
    # An unjudged or dropped listing has no page: its photos have not been cleared.
    if r is None or r["judged"] is None or r["dropped"]:
        return None
    c = s.common
    if wait:
        detail = sweep.fill_detail(db, s, LLM(c.llm_url, c.llm_key, c.llm_model), dict(r))
    else:
        detail = json.loads(r["detail"]) if r["detail"] else {}
    if detail.get("dropped"):  # a photo on its own page was not clear
        return None
    cards = twins.cards(db, [dict(r)])
    # Dropped by a read of its page that ended since the row was read: a twin may still show.
    with db.tx() as conn:
        group = votes.group(conn, listing_id)
    if not cards or not group:
        return None
    return {
        "r": dict(r) | {k: cards[0][k] for k in ("liked", "reason")},  # the statue's, as its card
        **group.answer(),
        "shops": cards[0]["shops"],
        "photos": detail.get("photos") or ([r["photo"]] if r["photo"] else []),
        "facts": [(FACT_LABELS[k], v) for k, v in (detail.get("facts") or {}).items()],
        "text": detail.get("text", ""),
        "tags": json.loads(r["tags"]),
    }


def shelf_filters(db: DB) -> dict[str, list[tuple[str, str]]]:
    """The collection's filters as (value, word) choices; '' is no filter."""
    everything = collection.find(db)
    return {
        "show": [("", "Everything"), *collection.GROUPS.items()],
        "franchise": [("", "All"), ("-", "Not set")]
        + [(x, x) for x in sorted({i["franchise"] for i in everything if i["franchise"]})],
        "vendor": [("", "All")]
        + [(x, x) for x in sorted({i["vendor"] for i in everything if i["vendor"]})],
    }


def paid(items: list[dict]) -> tuple[str, str]:
    """What the pieces cost, and a note when some have no price on record."""
    unpriced = sum(1 for i in items if i["gbp_paid"] is None)
    note = f"{unpriced} with no price on record" if unpriced else ""
    return gbp(sum(i["gbp_paid"] or 0 for i in items)), note


def orders(db: DB) -> dict[str, list[dict]]:
    """What is on order or waiting to be chased, by state."""
    by_state: dict[str, list[dict]] = {}
    items = collection.find(db, show="open")
    for i in sorted(items, key=lambda i: (i["state"], i["vendor"], i["bought"])):
        by_state.setdefault(i["state"], []).append(i)
    return by_state


def piece_facts(i: dict, tz: str = "UTC") -> list[tuple[str, str, bool]]:
    """A piece's facts after its state: (label, value, whether the value is a number)."""
    cost = gbp(i["gbp_paid"])
    if i["amount"] and i["currency"] and i["currency"] != "GBP":
        cost += f" ({i['amount']:.2f} {i['currency']})"
    return [
        ("Record", i["id"], True),
        ("Maker", i["maker"] or "Not set", False),
        ("Franchise", i["franchise"] or "Not set", False),
        ("Seller", i["vendor"] or "Not known", False),
        ("Order", i["order_ref"] or "No reference", True),
        ("Bought", bought(i, tz), True),
        ("Paid", cost, True),
        ("Seller says", i["seller_status"] or "Nothing on record", False),
        ("Kind", i["kind"] or "Not set", False),
    ]
