"""One sweep: read every shop, store what it showed, judge what is new, mail what is worth
showing.

The order matters. A listing is marked seen only after the mail that carried it went, so a
failed send leaves it new for the next sweep. A shop read for the first time is recorded at
once and announces nothing. A listing the model did not answer for is neither mailed nor
marked seen: it is asked about again next time. Nor is one the keyword pass cannot read. A shop
whose listings cannot be stored is recorded as failed, and the others go on.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from fieldkit import collect, design, images, mail, notify, runs, seen, verdict
from fieldkit.db import DB
from fieldkit.llm import LLM
from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image, ImageChops

from . import judge, profile, sources, twins, votes
from .config import Settings

log = logging.getLogger(__name__)
ENV = Environment(
    loader=FileSystemLoader([Path(__file__).parent / "templates", design.PATH]),
    autoescape=select_autoescape(["html"]),
)
MAX_PICKS, MAX_REST = 20, 40
# The mail goes out in one Microsoft Graph request, which may hold 4 MB, and its photos are
# base64 twice by then. Over that it is lost after the relay has taken it, so the photos
# shrink until all of them fit.
MAX_PHOTO_BYTES = 1_900_000
SIDES = (640, 560, 480, 400, 320)
MAX_DETAIL_TRIES = 3
HASH_PER_SWEEP = 300
# Reserved for a failed gallery check. Never accept this marker from a model reason.
PAGE_DROP = "hidden: a photo on its page"
RESTORED = json.dumps({"complete": True, "restored": True})
HEARTBEAT = "heartbeat_week"
LAST_MAIL = "last_mail"
HELD = "held_notes"


def today(timezone: str) -> dt.datetime:
    return dt.datetime.now(ZoneInfo(timezone))


class Listing(collect.Item):
    """A collected item with the full name check, empty for an uncut name."""

    def __init__(self, i: collect.Item, check: str | None):
        super().__init__(i.key, i.name, i.url, i.price, i.image, i.tags, i.source)
        self.name_check = check


def checked_names(read, prof: dict) -> list[collect.Item]:
    """Check the whole name before collect.run shortens it for the page and the model."""
    items = list(read())
    for at, i in enumerate(items):
        if isinstance(i.name, str) and len(i.name) > collect.MAX_NAME:
            name = i.name.encode("utf-8", "replace").decode()
            text = name.lower()
            blocked = any(profile.has(w, text) for w in prof["exclude"] + prof["never"])
            check = "excluded" if blocked else hashlib.sha256(name.encode()).hexdigest()
            items[at] = Listing(i, f"{profile.keyword_version(prof)}:{check}")
    return items


def stored_item(r) -> Listing:
    item = collect.Item(
        r["key"], r["name"], r["url"], r["price"], r["image"], json.loads(r["tags"]), r["source"]
    )
    return Listing(item, r["name_check"])


def name_check(i: collect.Item) -> str | None:
    return i.name_check if isinstance(i, Listing) else ""


def sig(i: collect.Item) -> str:
    """What a verdict was given for: the title, the tags, the link (the keywords read it),
    and whether there was a photo, so one given on the words alone ends when a photo comes."""
    told = [i.name, i.tags, i.url, bool(i.image)]
    if check := name_check(i):
        told.append(check.partition(":")[2])  # a rules edit alone is not a rename
    return hashlib.sha256(json.dumps(told).encode()).hexdigest()[:16]


def full(raw: bytes, img_dir: Path) -> str:
    """A large copy for the listing's own page, kept beside the small one."""
    old = hashlib.sha256(raw).hexdigest()[:24] + "-l.jpg"  # the name before fieldkit 0.5
    if (img_dir / old).exists():
        return old  # a gallery already holding it must not gain a second copy
    return images.store(raw, img_dir, 1600)


def _profile(white: Image.Image, n: int) -> list[int]:
    """How white each of the ``n`` columns is, 0 to 255."""
    return list(white.resize((n, 1), Image.Resampling.BOX).get_flattened_data())


def _edge(col: list[int]) -> int | None:
    """Where the picture starts after a white bar at the start of ``col``: the first column
    mostly not white, reached within a few pixels of the bar's end (JPEG blur), or None. A
    studio background fades into the figure over many pixels and gives None."""
    i = next((i for i, v in enumerate(col) if v < 253), len(col))
    if i < 0.03 * len(col):  # a real white run first, not a blur
        return None
    return next((j for j in range(i, min(i + 9, len(col))) if col[j] <= 51), None)


def _bars(col: list[int], n: int) -> tuple[int, int] | None:
    """The widths of two equal white bars at the start and end of ``n`` columns, or None."""
    a, b = _edge(col), _edge(col[::-1])
    if a is None or b is None or min(a, b) < 0.03 * n or abs(a - b) > 0.02 * n or a + b >= n:
        return None
    return a, b


def unbar(name: str, img_dir: Path) -> str:
    """The stored photo's name, or that of a new copy without the solid white bars some shops
    pad a portrait or landscape picture with. Side bars are cut; top and bottom bars are cut
    too, unless the rest is wider than tall: the phone crops to 4:5, so they are painted black.
    The copy keeps the size of the original. Any file that cannot be read, or that has more
    pixels than fieldkit decodes, keeps its name."""
    try:
        seen_as = Image.open(img_dir / name)
        if seen_as.size[0] * seen_as.size[1] > images.MAX_PIXELS:  # size read, pixels not
            return name
        img = seen_as.convert("RGB")
        w, h = img.size
        r, g, b = img.split()
        white = ImageChops.darker(ImageChops.darker(r, g), b).point(
            lambda v: 255 if v >= 245 else 0
        )
        across = _profile(white, w)
        down = _profile(white.transpose(Image.Transpose.TRANSPOSE), h)
        side, tall = _bars(across, w), _bars(down, h)
        # a white edge on the other axis too is a white background, not padding
        if bool(side) == bool(tall) or max(down[0], down[-1]) >= 250 and side:
            return name
        if max(across[0], across[-1]) >= 250 and tall:
            return name
        wide = tall is not None and w > h - sum(tall)  # the extra pixel below is not counted
        if side:  # one more pixel: the edge's own blend is no longer white but not picture
            img = img.crop((side[0] + 1, 0, w - side[1] - 1, h))
        elif tall and wide:
            img.paste((0, 0, 0), (0, 0, w, tall[0] + 1))
            img.paste((0, 0, 0), (0, h - tall[1] - 1, w, h))
        elif tall:
            img = img.crop((0, tall[0] + 1, w, h - tall[1] - 1))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=85)
        tag = name.rsplit(".", 1)[0].partition("-")[2]  # "" the list copy, "l" the old large
        side_px = {"": images.MAX_SIDE, "l": 1600}.get(tag) or int(tag)
        return images.store(out.getvalue(), img_dir, side_px)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("white bars of %s: %s", name, type(e).__name__)
        return name


def store(db: DB, items: list[collect.Item]) -> None:
    stamp = runs.now()
    with db.tx() as c:
        c.executemany(
            "INSERT INTO listings (source, key, name, url, price, image, tags, first_seen,"
            " last_seen, name_check) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(source, key) DO UPDATE SET name = excluded.name, url = excluded.url,"
            " price = excluded.price, image = excluded.image, tags = excluded.tags,"
            " last_seen = excluded.last_seen, name_check = excluded.name_check",
            [
                (
                    i.source,
                    i.key,
                    i.name,
                    i.url,
                    i.price,
                    i.image,
                    json.dumps(i.tags),
                    stamp,
                    stamp,
                    name_check(i),
                )
                for i in items
            ],
        )
        # A shop can rename a listing after it was judged. In the same write, a verdict given
        # for another title or other tags stops counting: the listing is not shown again
        # until the model has answered for these.
        c.executemany(
            "UPDATE listings SET judged = NULL, liked = NULL WHERE source = ? AND key = ?"
            " AND judged_as != '' AND judged_as != ? AND dropped = 0",
            [(i.source, i.key, sig(i)) for i in items],
        )


def pending(db: DB, source: str, showing: set[str]) -> list[collect.Item]:
    """Listings still owed a verdict or a mail that the shop no longer shows on the page
    read: held over a cap, unanswered, or in a mail that failed, and since pushed off it."""
    rows = db.all(
        "SELECT * FROM listings l WHERE l.source = ? AND NOT EXISTS (SELECT 1 FROM seen x"
        " WHERE x.source = l.source AND x.key = l.key)",
        source,
    )
    return [stored_item(r) for r in rows if r["key"] not in showing]


def unjudged(db: DB, source: str, showing: set[str]) -> list[collect.Item]:
    """Listings the shop renamed, whose new verdict has not come, and which it no longer
    shows on the page read: without these the recheck would never be made."""
    rows = db.all(
        "SELECT * FROM listings WHERE source = ? AND judged IS NULL AND judged_as != ''"
        " AND dropped = 0",
        source,
    )
    return [stored_item(r) for r in rows if r["key"] not in showing]


def last_mail(db: DB) -> dict | None:
    """The saved copy of the last mail, or None once a listing in it is no longer clear:
    dropped since, or renamed and waiting for its verdict."""
    m = db.get(LAST_MAIL, None)
    if not m:
        return None
    ids = m.get("ids", [])
    marks = ",".join("?" * len(ids))
    clear = db.one(
        f"SELECT COUNT(*) n FROM listings WHERE id IN ({marks}) AND dropped = 0"
        " AND judged IS NOT NULL",
        *ids,
    )
    return m if clear["n"] == len(ids) else None


def row(db: DB, i: collect.Item) -> dict:
    r = db.one("SELECT * FROM listings WHERE source = ? AND key = ?", i.source, i.key)
    return dict(r) if r else {}


def photo(db: DB, s: Settings, listing: dict) -> str:
    """The stored copy of the listing's first photo, fetched once; '' when there is none."""
    if listing["photo"] and (s.img_dir / listing["photo"]).is_file():
        return listing["photo"]
    name = images.download(listing["image"], s.img_dir, referer=listing["url"])
    if name:
        name = unbar(name, s.img_dir)
        db.run("UPDATE listings SET photo = ? WHERE id = ?", name, listing["id"])
        twins.fingerprint(db, s, listing | {"photo": name, "photo_hash": None})
    return name


def restorable(r: dict) -> bool:
    """Only a page photo can hide a previously cleared listing. A shop may since have
    changed the title, tags or link while it was hidden."""
    if not (r["dropped"] and r["reason"] == PAGE_DROP and r["judged"] and r["judged_as"]):
        return False
    return sig(stored_item(r)) == r["judged_as"]


def restore(db: DB, listing_id: int) -> bool:
    """Keep the cleared cover only. A completed detail prevents another gallery read."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
        if not row or not restorable(dict(row)):
            return False
        c.execute(
            "UPDATE listings SET dropped = 0, reason = ?, detail = ? WHERE id = ?",
            ("Restored from Hidden listings.", RESTORED, listing_id),
        )
        return True


def detail_done(listing: dict) -> bool:
    """Whether the listing's own page is read for good: whole, or tried often enough."""
    old = json.loads(listing["detail"]) if listing["detail"] else {}
    return bool(old) and (old.get("complete", True) or old.get("tries", 0) >= MAX_DETAIL_TRIES)


def _stored_detail(db: DB, listing_id: int) -> dict:
    """Another read can hide or restore this listing while the shop is answering."""
    r = db.one("SELECT detail, dropped, judged FROM listings WHERE id = ?", listing_id)
    if not r or r["dropped"] or r["judged"] is None:
        return {"dropped": True}
    return json.loads(r["detail"] or "{}")


def fill_detail(db: DB, s: Settings, model: LLM, listing: dict) -> dict:
    """Fetch a listing's own page: every photo at full size, the description, and the facts
    in it. The listing's verdict covered its first photo only, so the page's photos are shown
    once the model has cleared them, and one that is not clear drops the whole listing
    (``{"dropped": True}``). Kept once it is whole; a read that missed a photo or an answer
    is tried again on a later view, a few times. Returns what there is, {} when nothing."""
    old = json.loads(listing["detail"]) if listing["detail"] else {}
    if detail_done(listing):
        return old
    try:
        got = sources.detail(listing["source"], listing["key"], listing["url"], listing["image"])
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("detail for listing %s failed: %s", listing["id"], type(e).__name__)
        return _stored_detail(db, listing["id"])
    files, missed = [], 0
    was: dict[str, set[str]] = {}  # cropped name -> the names it came from
    for url in got["images"]:
        try:
            big = full(images.fetch(url, listing["url"]), s.img_dir)
            files.append(unbar(big, s.img_dir))
            was.setdefault(files[-1], set()).add(big)
        except Exception as e:  # pylint: disable=broad-exception-caught
            missed += 1
            log.warning("detail photo failed: %s", type(e).__name__)
    cleared = old.get("photos", [])
    # a photo cleared before bars were cut is under its old name: not asked about again
    fresh = [f for f in dict.fromkeys(files) if f not in cleared and not was[f] & set(cleared)]
    clear: bool | None = True
    if fresh:
        shots = [images.as_jpeg((s.img_dir / f).read_bytes(), 768) for f in fresh]
        clear = judge.gallery(db, model, listing["name"], [x for x in shots if x])
    # The web and phone can read the same gallery concurrently. A late answer must
    # not overwrite a restoration, or a decision for a different version of the listing.
    current = (
        " WHERE id = ? AND dropped = 0 AND detail != ? AND judged_as = ? AND judged IS NOT NULL"
    )
    expected = (listing["id"], RESTORED, listing["judged_as"])
    if clear is False:
        db.run(
            "UPDATE listings SET dropped = 1, reason = ?, detail = ''" + current,
            PAGE_DROP,
            *expected,
        )
        return _stored_detail(db, listing["id"])
    facts = judge.facts(db, model, got["text"])
    detail = {
        "photos": cleared + fresh if clear else cleared,
        "text": got["text"] or old.get("text", ""),
        "facts": facts or old.get("facts", {}),
        # A page with no photo of the product is a page that did not load as one.
        "complete": bool(files) and not missed and clear is True and facts is not None,
        "tries": old.get("tries", 0) + 1,
    }
    # Stored even when empty, so the count of tries is kept and the retries end.
    db.run("UPDATE listings SET detail = ?" + current, json.dumps(detail), *expected)
    return _stored_detail(db, listing["id"])


def needs_name(db: DB, i: collect.Item) -> bool:
    """A profile edit can invalidate a shortened name while another listing is judged."""
    check = name_check(i)
    return check != "" and profile.name_allowed(i.name, check, profile.load(db)) is None


def keywords(i: collect.Item, prof: dict) -> int | None:
    """The listing's score by the keywords and the likes, below 0 to hide it; None when they
    cannot be read on it, and it is then held for the next sweep."""
    try:
        allowed = profile.name_allowed(i.name, name_check(i), prof)
        if allowed is None:
            return None
        if not allowed:
            return -1
        if name_check(i):
            # Cutting the name can turn part of a word into a whole excluded word.
            # The full name passed. Check tags and link, then rank the display text.
            if profile.score("", i.tags, i.url, prof)[0] < 0:
                return -1
            prof = prof | {"exclude": [], "never": []}
        return profile.score(i.name, i.tags, i.url, prof)[0]
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("held a listing from %s: %s", i.source, type(e).__name__)
        return None


def judge_new(db: DB, s: Settings, model: LLM, prof: dict, new: list[collect.Item]) -> dict:
    """Sort this sweep's new listings. Returns the listing rows under ``picks`` and ``rest``,
    and under ``over``, ``unanswered`` and ``unchecked`` the (shop, key) pairs to leave unseen:
    over a cap, not answered by the model, or not read by the keyword pass. ``one_per_statue``
    then reduces the picks."""
    out: dict = {
        "picks": [],
        "rest": [],
        "hidden": 0,
        "unanswered": [],
        "unchecked": [],
        "over": [],
    }
    out.update(answered=0, asked=0)
    # What matches his likes is asked about first, so the cap holds over the rest instead.
    scored = [(keywords(i, prof), i) for i in new]
    for score, i in sorted(scored, key=lambda x: -(x[0] or 0)):
        r = row(db, i)
        if r["dropped"]:  # held over from an earlier sweep and dropped since, by its own page
            out["hidden"] += 1
            continue
        if score is None or needs_name(db, i):
            out["unchecked"].append((i.source, i.key))
            continue
        if score < 0:
            record(db, r["id"], i, (True, 0, "hidden by a keyword"))
            out["hidden"] += 1
            continue
        if out["asked"] >= s.judge_cap:
            out["over"].append((i.source, i.key))
            continue
        got, name = ask(db, s, model, prof, r, i)
        # A photo that would not download cost no model call, so it uses none of the cap.
        out["asked"] += not (got is None and r["image"] and not name)
        if needs_name(db, i):
            out["unchecked"].append((i.source, i.key))
            continue
        if got is None:
            out["unanswered"].append((i.source, i.key))
            continue
        dropped, liked, reason = got
        out["answered"] += 1
        record(db, r["id"], i, got)
        if dropped:
            out["hidden"] += 1
            continue
        r.update(dropped=0, liked=liked, reason=reason, photo=name)
        out["picks" if liked >= 2 else "rest"].append(r)
    out["picks"] = in_order(out["picks"], prof)
    return out


def one_per_statue(db: DB, s: Settings, model: LLM, out: dict, pair: bool) -> None:
    """Group the picks, once everything that can change a listing's verdict has run, then
    keep one pick per statue and cut the mail to its limit. A statue held over keeps every
    one of its listings unseen, so it is not lost if its representative is dropped later."""
    if pair:  # also with no pick: a new photo can make an old link a placeholder's
        twins.group(db, s, model, out["picks"], s.twin_cap, out["rest"])
        # A shop's listing of a statue that is a pick elsewhere is a pick, as New and Today have it.
        prof = profile.load(db)

        def current(r: dict) -> bool:
            return profile.name_allowed(r["name"], r["name_check"], prof) is True

        for r in list(out["rest"]):
            liked = max((card["liked"] for card in twins.cards(db, [r], current)), default=0)
            if liked >= 2:
                out["rest"].remove(r)
                out["picks"].append(r | {"liked": liked})
        out["picks"] = in_order(out["picks"], prof)
        # One listing per statue over the whole mail: a pick stands for its statue before any
        # other listing of it does.
        kept = {id(r) for r in twins.settle(db, out["picks"] + out["rest"])}
        for kind in ("picks", "rest"):
            out[kind] = [r for r in out[kind] if id(r) in kept]
    # One mail carries only so many. The rest stay new, so the next sweep's mail has them.
    for kind, most in (("picks", MAX_PICKS), ("rest", MAX_REST)):
        for r in out[kind][most:]:
            out["over"] += [(r["source"], r["key"]), *r.get("also", [])]
        out[kind] = out[kind][:most]


def ask(db: DB, s: Settings, model: LLM, prof: dict, r: dict, i: collect.Item):
    """(the model's verdict or None, the stored photo's name). A listing that has a photo
    the app could not fetch gets no verdict: it would be one on the title alone."""
    name = photo(db, s, r)
    if r["image"] and not name:
        return None, ""
    jpeg = images.as_jpeg((s.img_dir / name).read_bytes(), 768) if name else None
    if needs_name(db, i):  # downloading the photo can take time
        return None, name
    return judge.listing(db, model, prof, i.name, i.source, i.tags, jpeg), name


def record(db: DB, listing_id: int, i: collect.Item, got: tuple[bool, int, str]) -> None:
    db.run(
        "UPDATE listings SET dropped = ?, liked = ?, reason = ?, judged = ?, judged_as = ?"
        " WHERE id = ? AND reason != ?",
        int(got[0]),
        got[1],
        got[2] if got[2] != PAGE_DROP else "",
        runs.now(),
        sig(i),
        listing_id,
        PAGE_DROP,  # a drop by the listing's own page outlasts any verdict on its first photo
    )


def recheck(
    db: DB, s: Settings, model: LLM, prof: dict, known: list[collect.Item], budget: int
) -> tuple[int, int]:
    """Judge again the listings whose title or tags changed since their verdict (``store``
    has already hidden them). A listing already dropped stays dropped. Returns how many the
    model answered for and how many it did not; one with no answer, or that the keyword pass
    cannot read, stays hidden and is asked about again next sweep."""
    answered = unanswered = 0
    for i in known:
        r = row(db, i)
        if not r or not r["judged_as"] or r["dropped"]:
            continue
        if r["judged"] and r["judged_as"] == sig(i):
            continue
        score = keywords(i, prof)
        if score is None or needs_name(db, i):
            continue
        if score < 0:
            record(db, r["id"], i, (True, 0, "hidden by a keyword"))
            continue
        if budget <= 0:
            continue
        budget -= 1
        got, _ = ask(db, s, model, prof, r, i)
        if needs_name(db, i):
            continue
        if got is None:
            unanswered += 1
        else:
            answered += 1
            record(db, r["id"], i, got)
    return answered, unanswered


def held_notes(db: DB, sorted_: dict, dropped: dict[str, int]) -> list[str]:
    """What the last sweep left for the next one, and how many malformed listings each shop's
    read left out (``dropped``), for the Runs page; a mail does not say it."""
    left = {
        why: sum(len(seen.fresh(db, source, [key])) for source, key in sorted_[why])
        for why in ("unanswered", "unchecked", "over")
    }
    out = []
    if left["unanswered"]:
        out.append(
            f"The model did not answer for {left['unanswered']} new listing(s);"
            " they will be tried again on the next sweep."
        )
    if left["unchecked"]:
        out.append(
            f"The keywords could not be checked on {left['unchecked']} new listing(s);"
            " they will be tried again on the next sweep."
        )
    if left["over"]:
        out.append(f"{left['over']} more new listing(s) are held over to the next sweep.")
    return out + [f"{name}: {n} listing(s) dropped: malformed." for name, n in dropped.items()]


# Where a Good or Bad pressed in a mail sent before 2026-12-15 is recorded. No new mail links
# to it; it goes after 2027-01-15.
MAIL_RATE = "/mail/rate"
# The page rating every listing one mail named.
RATE_PAGE = "/rate"


def rate_link(db: DB, s: Settings, picks: list, rest: list) -> str:
    """The address rating the mail's listings, in its order, picks first: the Rate screen on
    an iPhone, the page elsewhere. "" when there are none."""
    return verdict.rate_app_link(db, s.common, RATE_PAGE, [r["id"] for r in picks + rest])


def fitted(s: Settings, picks: list, rest: list) -> dict[str, bytes]:
    """The mail's photos by file name, the picks' first, ``MAX_PHOTO_BYTES`` in all. The rest's
    shrink first, then the picks'; what still does not fit is left out, from the end."""
    made: dict[str, bytes] = {}
    full, least = SIDES[0], SIDES[-1]
    for big, small in [(full, x) for x in SIDES] + [(x, least) for x in SIDES[1:]]:
        made = {}
        for r, side in [(r, big) for r in picks] + [(r, small) for r in rest]:
            if r["photo"] and r["photo"] not in made:
                if jpeg := mail.thumb(s.img_dir / r["photo"], side):
                    made[r["photo"]] = jpeg
        if sum(map(len, made.values())) <= MAX_PHOTO_BYTES:
            return made
    while sum(map(len, made.values())) > MAX_PHOTO_BYTES:
        made.popitem()
    return made


def render(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    s: Settings,
    picks: list,
    rest: list,
    notes: list,
    subject: str,
    heading: str,
    summary: str = "",
    rate: str = "",
):
    """(html, text, photos) for the mail and for its copy on the web. ``rate`` (``rate_link``)
    is where its "Open in Okimono" button goes; without one it goes to New."""
    c = s.common
    photos = mail.Photos(domain=c.name, limit=MAX_PICKS + MAX_REST + 1)
    photos.add("icon", design.icon_jpeg("okimono"))
    for name, jpeg in fitted(s, picks, rest).items():
        photos.add(name, jpeg)
    ctx = {
        "picks": picks,
        "rest": rest,
        "notes": notes,
        "title": subject,
        "heading": heading,
        "summary": summary,
        "date": f"{today(c.timezone):%a %d %b}",
        "d": design.mail("okimono"),
        # Only a mail with listings is saved as a web copy; the weekly heartbeat is not.
        "web": (
            (c.link("/mail"), "Read this on the web")
            if picks or rest
            else (c.link("/new"), "Open Okimono")
        ),
    }
    ctx["open"] = rate or mail.open_link(c, "/new", "new")
    ctx["link"] = c.link
    tpl = ENV.get_template("mail.html")
    html = mail.render(
        tpl, count=len(picks) + len(rest), src=photos.src, icon=photos.src("icon"), **ctx
    )
    web = tpl.render(
        src=lambda k: f"/img/{k}" if k else "", icon="/design/icons/okimono.svg", **ctx
    )
    text = "\n".join(
        [subject, "", f"Open in Okimono: {ctx['open']}", ""]
        + [
            f"{r['name']}  {m['price']}  {c.link('/listing/' + str(m['id']))}"
            for r in picks + rest
            for m in r.get("shops", [r])
        ]
        + ["", *notes]
    )
    return html, text, photos, web


def deliver(db: DB, s: Settings, sorted_: dict, send: bool) -> str:
    """Mail the picks and the rest; 'sent', 'off' or 'failed: <reason>'."""
    c = s.common
    prof = profile.load(db)

    def eligible(r: dict) -> bool:
        score = keywords(stored_item(r), prof)
        return score is not None and score >= 0

    def shops_for(r: dict) -> list[dict]:
        # A page can drop a listing or the rules can change while the model is answering.
        shops = []
        for source, key in [(r["source"], r["key"]), *r.get("also", [])]:
            member = db.one(BY_KEY, source, key)
            if not member or member["dropped"]:
                continue
            shop = dict(member)
            if eligible(shop):
                shops.append(shop)
            else:
                sorted_.setdefault("unchecked", []).append((source, key))
        return shops

    # A pick brings along older shops too. Check them before choosing the title and reason.
    ready = [shops[0] for r in sorted_["picks"] if (shops := shops_for(r))]
    picks = twins.cards(db, ready, eligible)
    rest = []
    for r in sorted_["rest"]:
        shops = shops_for(r)
        if shops:
            rest.append(shops[0] | {"shops": shops})
    if not picks and not rest:
        return "nothing new"
    day = today(c.timezone)
    subject = f"Okimono: {len(picks)} for you, {len(rest)} other new ({day:%d %b})"
    html, text, photos, web = render(
        s,
        picks,
        rest,
        sorted_.get("notes", []),
        subject,
        f"{len(picks)} for you, {len(rest)} other new",
        rate=rate_link(db, s, picks, rest),
    )
    owned = list(dict.fromkeys(m["id"] for r in picks + rest for m in r["shops"]))
    saved = {"subject": subject, "html": web, "ids": owned}
    db.put(LAST_MAIL, saved | {"at": runs.now(), "sent": False})
    if not send or not c.mail_on:
        return "off"
    result = mail.send(
        c.smtp_host,
        c.smtp_port,
        c.mail_from,
        c.mail_to,
        subject,
        html,
        text,
        photos,
        "Okimono",
    )
    notify.keep(db, subject, "", result, link=c.link("/"), common=c)
    if result == "sent":
        db.put(LAST_MAIL, saved | {"at": runs.now(), "sent": True})
        stamp = runs.now()
        for listing_id in owned:
            m = db.one("SELECT source, key FROM listings WHERE id = ?", listing_id)
            # It went, so it is not news again, though it was held or its own shop was not read.
            # A shop not read for the first time yet keeps its baseline to come.
            if seen.baselined(db, m["source"]):
                seen.commit(db, m["source"], [m["key"]])
            # A shop of the statue mailed before keeps the date it was first mailed.
            db.run(
                "UPDATE listings SET mailed = ? WHERE id = ? AND mailed IS NULL", stamp, listing_id
            )
        if picks:
            path = c.link(f"/listing/{picks[0]['id']}")
            first, more = picks[0], len(picks) - 1
            title, body, button = notify.compose(
                "New for you",
                first["name"],
                [first["price"], first["source"], f"{more} more" if more else ""],
                "listing",
            )
            # One call: the channels, then the phones (off unless APNS_* is set), then the
            # history. The answer is the channels' alone, so the mail and the run read as before.
            pushed = notify.send(
                c.apprise_urls,
                title,
                body,
                path,
                button,
                db=db,
                common=c,
                open=f"listings/{first['id']}",
                collapse=f"listing-{first['id']}",
            )
            log.info("alert: %s", pushed)
    return result


def heartbeat(db: DB, s: Settings) -> str:
    """On a Monday with nothing to show, one short mail a week says the watch still runs."""
    c = s.common
    day = today(c.timezone)
    week = f"{day.isocalendar().year}-{day.isocalendar().week}"
    if not c.mail_on or day.weekday() != 0 or db.get(HEARTBEAT, "") == week:
        return "nothing new"
    subject = f"Okimono: nothing new, still running ({day:%d %b})"
    html, text, photos, _ = render(
        s, [], [], [], subject, "Nothing new", "The watch is still running."
    )
    result = mail.send(
        c.smtp_host,
        c.smtp_port,
        c.mail_from,
        c.mail_to,
        subject,
        html,
        text,
        photos,
        "Okimono",
    )
    notify.keep(db, subject, "", result, link=c.link("/runs"), common=c)
    if result == "sent":
        db.put(HEARTBEAT, week)
        return "nothing new"
    return result


WAITING = (
    "SELECT * FROM listings l WHERE judged IS NULL AND judged_as = '' AND dropped = 0"
    " AND EXISTS (SELECT 1 FROM seen x WHERE x.source = l.source AND x.key = l.key) ORDER BY id"
)


BY_KEY = "SELECT * FROM listings WHERE source = ? AND key = ?"


def in_order(picks: list[dict], prof: dict) -> list[dict]:
    """Picks as a mail lists them: the franchises the likes put first, then the best liked."""

    def place(r: dict) -> tuple[int, int]:
        text = " ".join([r["name"], *json.loads(r["tags"]), r["url"]])
        return profile.rank(text, prof), -r["liked"]

    return sorted(picks, key=place)


OWED = (
    "SELECT * FROM listings l WHERE liked >= 2 AND dropped = 0 AND judged IS NOT NULL"
    " AND mailed IS NULL AND EXISTS (SELECT 1 FROM seen x WHERE x.source = l.source"
    " AND x.key = l.key) ORDER BY liked DESC, id LIMIT ?"
)


def record_same(db: DB, r: dict, i: collect.Item, got: tuple[bool, int, str]) -> bool:
    """Store a verdict only if the listing still reads as it did when the model was asked,
    in one statement: a sweep in the server's process may have changed it meanwhile."""
    db.run(
        "UPDATE listings SET dropped = ?, liked = ?, reason = ?, judged = ?, judged_as = ?"
        " WHERE id = ? AND judged IS NULL AND name = ? AND tags = ? AND url = ? AND image = ?"
        " AND name_check IS ?",
        int(got[0]),
        got[1],
        got[2] if got[2] != PAGE_DROP else "",
        runs.now(),
        sig(i),
        r["id"],
        r["name"],
        r["tags"],
        r["url"],
        r["image"],
        r["name_check"],
    )
    return bool(db.one("SELECT 1 FROM listings WHERE id = ? AND judged IS NOT NULL", r["id"]))


def ready_mail(db: DB, prof: dict) -> list[dict]:
    """Check owed picks again, leaving any that need a fresh shop read in the queue."""
    ready = []
    for r in db.all(OWED, -1):
        i = stored_item(r)
        score = keywords(i, prof)
        if score is None or needs_name(db, i):
            continue
        if score < 0:
            db.run(
                "UPDATE listings SET dropped = 1, liked = 0, reason = ? WHERE id = ?",
                "hidden by a keyword",
                r["id"],
            )
        else:
            ready.append(dict(r))
    return ready


def backlog(db: DB, s: Settings, cap: int, notify_on: bool = True) -> str:
    """Judge listings a baseline stored without a verdict, up to ``cap`` model calls, and
    mail the picks among them. The rest are only shown on the web. Returns a summary."""
    with runs.only(db) as mine:
        if not mine:
            return "backlog: failed: a sweep is running"
        return _backlog(db, s, cap, notify_on)


def _backlog(db: DB, s: Settings, cap: int, notify_on: bool) -> str:
    c = s.common
    model = LLM(c.llm_url, c.llm_key, c.llm_model)
    prof = profile.load(db) | {"ratings": votes.for_prompt(db)}
    asked = answered = held = 0
    for r in map(dict, db.all(WAITING)):
        if asked >= cap:
            break
        i = stored_item(r)
        if needs_name(db, i):
            held += 1
            continue
        score = keywords(i, prof)
        if score is None:
            continue
        if score < 0:
            record(db, r["id"], i, (True, 0, "hidden by a keyword"))
            continue
        got, name = ask(db, s, model, prof, r, i)
        asked += not (got is None and r["image"] and not name)
        if needs_name(db, i):
            held += 1
        elif got is not None:
            answered += record_same(db, r, i, got)
    left = len(db.all(WAITING))
    # Grouped before anything is mailed: a statue two shops list is one card, and the photo
    # check costs nothing.
    twins.group(db, s, model, ready_mail(db, profile.load(db)), s.twin_cap)
    note = "These were in the shops before the watch began."
    mails = []
    while True:
        prof = profile.load(db)
        owed = in_order(ready_mail(db, prof), prof)[:MAX_PICKS]
        if not owed:
            break
        picks = twins.settle(db, owed)
        sorted_ = {"picks": picks, "rest": [], "notes": [note]}
        mails.append(deliver(db, s, sorted_, notify_on))
        if mails[-1] != "sent":
            break
    out = f"backlog: {answered} judged, {left} left, mail {', '.join(mails) or 'none'}"
    if held:
        out += f", {held} awaiting a fresh shop read"
    if left > held and not answered and cap > 0:
        out += "; failed: nothing was judged"
    log.info("%s, model calls %s", out, model.usage.calls)
    return out


def pair_up(db: DB, s: Settings, cap: int) -> str:
    """Link the stored listings that two shops list as the same statue, up to ``cap`` model
    calls. Returns a summary."""
    with runs.only(db) as mine:
        if not mine:
            return "twins: failed: a sweep is running"
        c = s.common
        model = LLM(c.llm_url, c.llm_key, c.llm_model)
        twins.backfill(db, s, 1_000_000)
        picks = twins.recent(db)
        others = [r for r in twins.recent(db, 0) if r["liked"] < 2]
        linked = twins.group(db, s, model, picks, cap, others)
        out = f"twins: {linked} linked" + ("" if model.on else " (the model is off: photos only)")
        log.info("%s, model calls %s", out, model.usage.calls)
        return out


def run(
    db: DB,
    s: Settings,
    trigger: str = "schedule",
    notify_on: bool = True,
    sample: int = 0,
) -> int:
    """Run one sweep; returns its run id, or False when another sweep is still going.

    ``sample`` treats the newest N listings of each shop as new and marks nothing seen: a
    preview of the judging and the mail, which is rendered but not sent."""
    with runs.only(db) as mine:  # sweeps never overlap, across processes too
        if not mine:
            return False
        return _run(db, s, trigger, notify_on and not sample, sample)


def _run(db: DB, s: Settings, trigger: str, notify_on: bool, sample: int) -> int:
    """The steps, in this order; each needs what the one before it settled:

    1. read every shop (a failed read is skipped, not taken as empty);
    2. store what was read; work out which listings are new (a shop this fails for is recorded
       as failed and skipped);
    3. fetch the photos and fingerprint them (while judging, and a few old ones per sweep);
    4. judge the new listings;
    5. recheck the renamed ones, whose verdicts storing the rename cleared;
    6. group the picks into statues, then cut the mail to its limit;
    7. deliver (mail and alert);
    8. mark seen what was delivered or hidden, and not what is held.
    """
    run_id = runs.start(db, trigger)
    try:
        c = s.common
        twins.backfill(db, s, HASH_PER_SWEEP)  # old rows, a few per sweep
        model = LLM(c.llm_url, c.llm_key, c.llm_model)
        new: list[collect.Item] = []
        known: list[collect.Item] = []
        read: dict[str, list[str]] = {}  # the keys each shop showed this sweep
        dropped: dict[str, int] = {}  # how many malformed listings each shop's read left out
        prof = profile.load(db)
        jobs = [(name, partial(checked_names, fetch, prof)) for name, fetch in sources.jobs()]
        for got in collect.run(jobs):
            if got.dropped:
                dropped[got.name] = got.dropped
            if got.items is None:  # a failed read is not an empty one
                runs.source(db, run_id, got.name, error=got.error, seconds=got.seconds)
                continue
            # A feed read in pages can show one product twice when another is added between.
            got.items = list({i.key: i for i in got.items}.values())
            keys = [i.key for i in got.items]
            waiting: list[collect.Item] = []  # no longer shown, and still owed a verdict or mail
            renamed: list[collect.Item] = []  # no longer shown, and to be judged again
            try:
                store(db, got.items)
                fresh = set(seen.fresh(db, got.name, keys))
                if not sample:
                    renamed = unjudged(db, got.name, set(keys))
                    if seen.baselined(db, got.name):
                        waiting = pending(db, got.name, set(keys))
            except Exception as e:  # pylint: disable=broad-exception-caught
                log.warning("source %s failed: %s", got.name, type(e).__name__)
                runs.source(db, run_id, got.name, error=type(e).__name__, seconds=got.seconds)
                continue
            runs.source(db, run_id, got.name, count=len(got.items), seconds=got.seconds)
            new += got.items[:sample] if sample else [i for i in got.items if i.key in fresh]
            new += waiting
            known += [i for i in got.items if i.key not in fresh] + renamed
            read[got.name] = keys + [i.key for i in waiting]
        prof = profile.load(db) | {"ratings": votes.for_prompt(db)}
        sorted_ = judge_new(db, s, model, prof, new)
        again = (0, 0)
        if not sample:
            again = recheck(db, s, model, prof, known, s.judge_cap - sorted_["asked"])
        one_per_statue(db, s, model, sorted_, not sample)
        if sorted_["picks"] or sorted_["rest"]:
            result = deliver(db, s, sorted_, notify_on)
        elif (sorted_["unanswered"] or again[1]) and not (sorted_["answered"] or again[0]):
            result = "failed: the model did not answer"
        else:
            # With no shop read there is no saying that nothing is new; that has its own alert.
            result = heartbeat(db, s) if notify_on and read else "nothing new"
        held: dict[str, set[str]] = {}
        for source, key in sorted_["unanswered"] + sorted_["unchecked"] + sorted_["over"]:
            held.setdefault(source, set()).add(key)
        for name, keys in read.items():
            if sample:
                break
            if not seen.baselined(db, name):
                # Everything stored for the shop so far, a preview's listings included: none
                # of it is news.
                stored = db.all("SELECT key FROM listings WHERE source = ?", name)
                seen.commit(db, name, keys + [r["key"] for r in stored])
            elif result in ("sent", "nothing new") or result.startswith("failed: the model"):
                # What was mailed, hidden or already known is done with; what is held is not.
                seen.commit(db, name, [k for k in keys if k not in held.get(name, set())])
        if not sample:
            db.put(HELD, held_notes(db, sorted_, dropped))
        log.info("sweep %s: %s, model calls %s", run_id, result, model.usage.calls)
        # A sweep that read no shop says so, once until one works; a quiet run says nothing.
        runs.finish(db, run_id, alerts=result, common=s.common if notify_on else None, noun="sweep")
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.exception("sweep crashed")
        if notify_on:
            # Says why at once, before a write that may fail too (a full disk); the cluster's
            # alert on the age of the last success is the net under it. The error's name only:
            # its message may quote a shop.
            notify.crashed(db, s.common, e)
        runs.finish(db, run_id, status="failed", error=type(e).__name__, noun="sweep")
    return run_id
