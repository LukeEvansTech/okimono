"""The same statue listed by two shops: find it, confirm it, show it once.

Names find the candidates, in code and for nothing; only the model, looking at both photos,
says two are the same. Anything short of a yes (no photo, no model, no answer) leaves both
listings shown. A statue is stored as a group: each later listing points at the first one's id
in ``listings.twin_of``, and the first one has NULL.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import re
import sqlite3
import unicodedata
from itertools import batched
from typing import Callable

from fieldkit import images, runs
from fieldkit.db import DB
from fieldkit.llm import LLM
from PIL import Image

from . import judge, profile
from .config import Settings

log = logging.getLogger(__name__)
MAX_CANDIDATES = 3
# Words a shop adds to a name that say nothing about which statue it is: order status, the
# kind of thing, the material, the edition, and filler.
NOISE = set(
    "pre order preorder orders stock instock in out sold sale new available backorder "
    "statue statues figure figures figurine model kit garage resin pvc licensed licenced "
    "official authorized authentic collectible collectable scale studio studios "
    "edition ver version deluxe standard regular exclusive limited special bonus normal "
    "the a an of and for with by to on".split()
)
SCALE = re.compile(r"\b\d+\s*[/:]\s*\d+\b|\b\d+(?:\.\d+)?\s*(?:cm|mm|inch|in)\b")
LABEL = re.compile(r"\b(?:pre|back)[- ]?orders?\b|\bin[- ]?stock\b|\bscale\b")


# Photos of one statue differ by a few bits (a re-encode, a slight resize); a placeholder
# image shared by more than this many listings says nothing about any of them.
MAX_BITS = 6
PLACEHOLDER = 4
# Failed model calls in a row after which a pass asks no more new questions.
MAX_FAILURES = 3
# A statue is compared with picks first seen this recently, whether or not the shop's latest
# read still showed it: the readers see only a shop's newest products.
RECENT_DAYS = 180
# Ids named in one statement: SQLite may allow as few as 999 parameters.
GROUP = 500


def dhash(raw: bytes, side: int = 8) -> str | None:
    """A difference hash of an image as hex: grey, shrunk to (side+1) x side, one bit per pixel
    for whether it is brighter than its right-hand neighbour. None when it is not an image."""
    try:
        img = Image.open(io.BytesIO(raw)).convert("L").resize((side + 1, side), Image.LANCZOS)
    except (OSError, ValueError):
        return None
    px = list(img.tobytes())
    bits = "".join(
        "1" if px[y * (side + 1) + x] > px[y * (side + 1) + x + 1] else "0"
        for y in range(side)
        for x in range(side)
    )
    return f"{int(bits, 2):0{side * side // 4}x}"


def apart(one: str, other: str) -> int:
    """The number of bits two fingerprints differ by."""
    return (int(one, 16) ^ int(other, 16)).bit_count()


def plain(name: str) -> str:
    """A name in lower case, every character in its usual form, with no scale, size or order
    status."""
    # Shops disagree on accents ("Pokémon", "Pokemon"): drop the Latin ones.
    bare = re.sub("[\u0300-\u036f]", "", unicodedata.normalize("NFKD", name))
    text = unicodedata.normalize("NFKC", bare).casefold()
    return LABEL.sub(" ", SCALE.sub(" ", text))


def tokens(name: str) -> set[str]:
    """The informative words of a listing's name: lower case, brackets of any style and
    punctuation gone, scale and size gone, noise words gone."""
    return {w for w in re.findall(r"\w+", plain(name)) if w not in NOISE}


def alike(one: str, other: str) -> int:
    """How many informative words two names share when they read as one statue, else 0: at
    least two shared, and the smaller name's words (nearly) all in the larger. One word may be
    missing from a name of four or more, two from eight, and so on."""
    a, b = sorted((tokens(one), tokens(other)), key=len)
    shared = len(a & b)
    return shared if shared >= 2 and len(a) - shared <= len(a) // 4 else 0


def maker(name: str) -> list[str]:
    """The words before "Studio" in a name, [] when it names no studio. A shop may put the
    series first ("Love and Deepspace Summer Studio"), so only the last of them are the maker's."""
    text = plain(name)
    for studio in re.finditer(r"\bstudios?\b", text):
        before = re.split(r"[–—|()\[\]【】]|\s-\s", text[: studio.start()].rstrip())[-1]
        if words := re.findall(r"\w+", before):  # none before the one in "Studio Ghibli"
            return words
    return []


def few(one: str, other: str) -> int:
    """How many words two names share besides the maker, when both name the same one, else 0.
    Shops word one statue differently ("Ship Commander", "Fleet Colonel"), so names too far
    apart for ``alike`` are still worth a question when the maker and the character or the
    series agree. Words of one or two letters ("x", "vs") say nothing."""
    a, b = sorted((maker(one), maker(other)), key=len)
    if not a or b[-len(a) :] != a:
        return 0
    return sum(len(w) > 2 for w in (tokens(one) & tokens(other)) - set(a))


def candidates(name: str, others: list[tuple[int, str]], cap: int = MAX_CANDIDATES) -> list[int]:
    """The ids of the (id, name) pairs that could be the same statue: the names that read
    alike, best overlap first, then those that share the maker and little else."""
    scored = []
    for i, n in others:
        close = alike(name, n)
        if close or few(name, n):
            scored.append((-close, 0 if close else -few(name, n), i))
    return [i for *_, i in sorted(scored)][:cap]


def head(r: dict) -> int:
    return r["twin_of"] or r["id"]


def regroup(c: sqlite3.Connection) -> None:
    """Work ``twin_of`` out again from the links: each group is the listings joined by them,
    and its head the earliest id. Run whenever links are added or removed, in the transaction
    that does it: a group must never outlive its links."""
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for lk in c.execute("SELECT a, b FROM twin_links"):
        parent[find(lk["b"])] = find(lk["a"])
    members: dict[int, list[int]] = {}
    for x in list(parent):
        members.setdefault(find(x), []).append(x)
    want = {x: min(m) for m in members.values() for x in m if x != min(m)}
    have = {r["id"]: r["twin_of"] for r in c.execute("SELECT id, twin_of FROM listings")}
    c.executemany(
        "UPDATE listings SET twin_of = ? WHERE id = ?",
        [(want.get(x), x) for x, now in have.items() if now != want.get(x)],
    )


def link(db: DB, one: dict, other: dict, how: str, photo_hash: str = "") -> None:
    """Record that two listings are the same statue ('photo', with the fingerprint that
    matched, or 'model'), and put them, and everything already grouped with either, in one
    group. A table of links rather than a mark on a listing: when a photo link is later undone,
    exactly that pair is split and the groups the other links make stay."""
    first, second = sorted((one["id"], other["id"]))
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            "INSERT OR IGNORE INTO twin_links (a, b, how, photo_hash, made)"
            " VALUES (?, ?, ?, ?, ?)",
            (first, second, how, photo_hash, runs.now()),
        )
        regroup(c)


def recent(db: DB, least: int = 2) -> list[dict]:
    """Judged, shown listings liked at least ``least`` (the picks, unless told otherwise) and
    first seen within ``RECENT_DAYS``. Whether the latest read of the
    shop still showed one is not asked: a shop may well still have what its first page no
    longer lists, and a card keeps such a member, with its link."""
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=RECENT_DAYS)).strftime(
        runs.FORMAT
    )
    return [
        dict(r)
        for r in db.all(
            "SELECT * FROM listings WHERE liked >= ? AND dropped = 0 AND judged IS NOT NULL"
            " AND first_seen >= ? ORDER BY id",
            least,
            since,
        )
    ]


def jpeg(s: Settings, r: dict) -> bytes | None:
    if not r["photo"] or not (s.img_dir / r["photo"]).is_file():
        return None
    return images.as_jpeg((s.img_dir / r["photo"]).read_bytes(), 768)


def fingerprint(db: DB, s: Settings, r: dict) -> str:
    """The listing's photo hash, computed and kept on first need; '' when it has no usable
    photo."""
    if r["photo_hash"] is not None:
        return r["photo_hash"]
    path = s.img_dir / r["photo"]
    if not r["photo"] or not path.is_file():
        return ""  # nothing to hash yet: asked again once the photo is stored
    found = dhash(path.read_bytes()) or ""
    r["photo_hash"] = found
    db.run("UPDATE listings SET photo_hash = ? WHERE id = ?", found, r["id"])
    return found


def backfill(db: DB, s: Settings, limit: int) -> int:
    """Hash up to ``limit`` stored photos not yet hashed, every listing's and not only the
    picks': the placeholder check counts them all. Returns how many were tried."""
    rows = db.all(
        "SELECT * FROM listings WHERE photo != '' AND photo_hash IS NULL ORDER BY id DESC LIMIT ?",
        limit,
    )
    for r in rows:
        fingerprint(db, s, dict(r))
    return len(rows)


def near(db: DB, h: str) -> list[dict]:
    """Every listing, of any kind, whose photo is the same picture as hash ``h``."""
    return [
        x
        for x in db.all("SELECT id, source, photo_hash FROM listings WHERE photo_hash != ''")
        if apart(x["photo_hash"], h) <= MAX_BITS
    ]


def same_photo(db: DB, r: dict, pool: list[dict]) -> list[dict]:
    """The other shops' listings in ``pool`` whose photo is the same picture as ``r``'s. A
    picture shared by more than ``PLACEHOLDER`` listings is a placeholder or a logo: none."""
    if not r["photo_hash"]:
        return []
    found = near(db, r["photo_hash"])
    if len(found) > PLACEHOLDER:
        return []
    ids = {x["id"] for x in found}
    return [p for p in pool if p["id"] in ids and p["source"] != r["source"]]


def unlink_placeholders(db: DB) -> int:
    """Remove the photo links whose picture has since become a placeholder (more listings now
    show it), and work the groups out again. A link the model confirmed stays, and so do the
    others in the same group. Nobody is announced again: what was mailed stays mailed, and
    the listings simply show as separate cards."""
    gone = [
        (lk["a"], lk["b"])
        for lk in db.all("SELECT a, b, photo_hash FROM twin_links WHERE how = 'photo'")
        if lk["photo_hash"] and len(near(db, lk["photo_hash"])) > PLACEHOLDER
    ]
    if gone:
        with db.tx() as c:
            c.execute("BEGIN IMMEDIATE")
            c.executemany("DELETE FROM twin_links WHERE a = ? AND b = ?", gone)
            regroup(c)
    return len(gone)


def by_photo(db: DB, r: dict, pool: list[dict]) -> int:
    """Link ``r`` to the other shops' listings in ``pool`` that show the same photo. Returns
    the number of links made."""
    linked = 0
    for p in same_photo(db, r, pool):
        mine, theirs = (
            db.one("SELECT id, twin_of FROM listings WHERE id = ?", x["id"]) for x in (r, p)
        )
        if head(mine) != head(theirs):
            link(db, mine, theirs, "photo", r["photo_hash"])
            linked += 1
    return linked


def group(
    db: DB, s: Settings, model: LLM, picks: list[dict], cap: int, others: list[dict] | None = None
) -> int:
    """Link each of ``picks``, then each of ``others`` (the listings that are not picks), to
    the other shops' listings it is the same statue as: first the same photo (no question),
    then a similar name the model confirms from both photos. At most ``cap`` questions reach
    the model, the picks' first (an answer already stored costs none); once it is reached only
    photo matches and stored answers are applied. Returns the number of links made."""
    backfill(db, s, 1_000_000)  # every listing with a photo counts towards a placeholder
    unlink_placeholders(db)
    prof = profile.load(db)
    shown = {
        r["id"]: r for r in recent(db, 0) if profile.name_allowed(r["name"], r["name_check"], prof)
    }
    pool, asked, capped, failures = list(shown.values()), set(), False, 0
    mail = [shown[r["id"]] for r in picks + (others or []) if r["id"] in shown]
    # Every photo first: a pair it links needs no question.
    linked = sum(by_photo(db, r, pool) for r in mail)
    if not model.on:
        return linked
    # Picks and the rest have their own candidates, so neither crowds the other out. A pair of
    # picks is asked about before any other pair, then names that read alike before the rest.
    pairs = [
        (r, shown[i])
        for r in mail
        for pick in (True, False)
        for i in candidates(
            r["name"],
            [
                (p["id"], p["name"])
                for p in pool
                if p["source"] != r["source"] and p["photo"] and (p["liked"] >= 2) == pick
            ],
        )
    ]
    pairs.sort(
        key=lambda x: (
            -sum(p["liked"] >= 2 for p in x),
            not alike(x[0]["name"], x[1]["name"]),
        )
    )
    for r, p in pairs:
        mine = db.one("SELECT id, twin_of FROM listings WHERE id = ?", r["id"])
        theirs = db.one("SELECT id, twin_of FROM listings WHERE id = ?", p["id"])
        if head(mine) == head(theirs) or frozenset((r["id"], p["id"])) in asked:
            continue
        asked.add(frozenset((r["id"], p["id"])))
        if not capped and (cap <= 0 or failures >= MAX_FAILURES):
            log.warning(
                "twins: no more same-statue questions this pass (%s)",
                "cap reached" if cap <= 0 else f"{failures} failed calls in a row",
            )
            capped = True  # no new questions; photos and stored answers still count
        same, attempted, failed = judge.same(
            db,
            model,
            (r["source"], r["name"], jpeg(s, r)),
            (p["source"], p["name"], jpeg(s, p)),
            fresh=not capped,
        )
        cap -= attempted  # a call that timed out counts: the library counts only answers
        failures = (failures + 1) if failed else (0 if attempted else failures)
        if same:
            link(db, mine, theirs, "model")
            linked += 1
    return linked


def settle(db: DB, picks: list[dict]) -> list[dict]:
    """One pick per statue, in order. A pick left out because another stands for its statue
    is named in that one's ``also``, so that both are held or marked together. A statue
    already mailed under another shop's listing is still news: a new shop is a new chance to
    buy it, so the new pick is mailed (the card lists both shops)."""
    out: list[dict] = []
    stands: dict[int, dict] = {}
    for r in picks:
        key = head(db.one("SELECT id, twin_of FROM listings WHERE id = ?", r["id"]))
        if key in stands:
            stands[key].setdefault("also", []).append((r["source"], r["key"]))
            continue
        stands[key] = r
        out.append(r)
    return out


def cards(db: DB, rows: list[dict], include: Callable[[dict], bool] | None = None) -> list[dict]:
    """One card per statue: the earliest shown listing's row, with ``shops`` holding every
    shown listing of the statue. A dropped or unjudged member is never in it. Only the
    statues of ``rows`` are read, all as they are at one moment."""
    now: dict[int, dict] = {}
    shown: dict[int, list[dict]] = {}  # of the statues more than one shop lists
    with db.tx() as c:
        c.execute("BEGIN")
        for ids in batched(dict.fromkeys(r["id"] for r in rows), GROUP):
            marks = ",".join("?" * len(ids))
            for m in c.execute(
                f"SELECT id, twin_of, dropped FROM listings WHERE id IN ({marks})", ids
            ):
                now[m["id"]] = m
        for heads in batched(dict.fromkeys(head(m) for m in now.values()), GROUP):
            marks = ",".join("?" * len(heads))
            for m in c.execute(
                f"WITH twinned AS (SELECT twin_of FROM listings WHERE twin_of IN ({marks}))"
                " SELECT * FROM listings WHERE judged IS NOT NULL AND dropped = 0"
                " AND (twin_of IN twinned OR id IN twinned) ORDER BY id",
                heads,
            ):
                shown.setdefault(head(m), []).append(dict(m))
    out, done = [], set()
    for r in rows:
        mine = now[r["id"]]
        key = head(mine)
        if key in done:
            continue
        done.add(key)
        # The group is stood for by its earliest member that is judged and not dropped, so a
        # listing dropped meanwhile does not take its statue with it.
        members = shown.get(key) or ([] if mine["dropped"] else [r])
        if include:
            members = [m for m in members if include(m)]
        if members:
            best = max(members, key=lambda m: m["liked"])  # the reason is for that verdict
            told = {"liked": best["liked"], "reason": best["reason"]}
            out.append(members[0] | {"shops": members} | told)
    return out
