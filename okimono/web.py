"""Pages. Sign-in is the cluster's job (the route sits behind Pocket ID); /img is served on a
second, open route so a mail client can load photos without a session."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fieldkit import design, guard, images, metrics, pages, people, runs, scheduler, verdict
from fieldkit.db import DB

from . import collection, phone, profile, sweep, views, votes
from .config import Settings
from .db import open_db

SHELF_FILTERS = ("show", "franchise", "vendor", "q")
HERE = Path(__file__).parent
MAX_UPLOAD = 5_000_000
PHOTOS = threading.Lock()
STALE = "Not saved: the likes changed since that page was loaded. Here they are as they are now."
SAVED = "Saved. The next sweep judges new listings against these lists."
TABS = [
    ("shelf", "Collection", "/"),
    ("orders", "On order", "/orders"),
    ("new", "New", "/new"),
    ("profile", "Likes", "/profile"),
    ("runs", "Runs", "/runs"),
    ("notifications", "Notifications", "/notifications"),
    ("settings", "Settings", "/settings"),
]


def mail_rate(db: DB):
    """``act`` and ``undo`` for ``pages.mail_action``: a Good or Bad pressed in the mail, set
    through the write the phone's rating uses. ``act`` also answers what it replaced and the
    version it left, so Undo puts that back, and only while the rating is as the press left it."""
    # shortcut: Undo does not put back the name a listing was rated under. Keep the whole row
    # if that ever matters.

    def settle(fields: dict[str, str], back: bool) -> tuple:
        asked, rating = fields.get("listing", ""), fields.get("rating", "")
        if not asked.isdecimal() or rating not in ("good", "bad"):
            raise HTTPException(400)
        if not votes.shown(db, int(asked)):
            raise HTTPException(404)
        name = db.one("SELECT name FROM listings WHERE id = ?", int(asked))["name"]
        there = f"/listing/{asked}"
        if not back:
            with db.tx() as c:
                group = votes.group(c, int(asked))
            if group is None:
                raise HTTPException(404)
            held = group.held
            had = group.vote or {"rating": "", "reasons": []}
            left = group.version
            if had["rating"] != rating:
                try:
                    changed = votes.change(db, int(asked), rating, left)
                except verdict.Stale as e:
                    raise HTTPException(409, "The rating changed. Reload the listing.") from e
                if changed is None:
                    raise HTTPException(404)
                left = changed[1].version
            kept = {"held": held, "was": had["rating"], "why": ",".join(had["reasons"])}
            return f"Rated {rating}", f"{name} is rated {rating}.", there, kept | {"version": left}
        key, seen = fields.get("held", ""), fields.get("version", "")
        try:
            if not key.isdecimal() or not seen.isdecimal():
                raise verdict.Stale(0)
            why = [k for k in fields.get("why", "").split(",") if k]
            if not votes.change(db, int(asked), fields.get("was", ""), int(seen), why):
                raise verdict.Stale(0)
        except verdict.Stale:
            return "Left as it is", f"{name} has changed since, so nothing was changed.", there
        if not fields.get("was"):
            return "Rating removed", f"{name} is unrated again.", there
        return "Rating put back", f"{name} is rated {fields['was']} again.", there

    return (lambda fields: settle(fields, False)), (lambda fields: settle(fields, True))


def rate_page(db: DB):
    """``items`` and ``rate`` for ``verdict.rate_page``: every listing a mail named, rated as
    its statue, the way a press in the mail is."""

    def items(keys: list[str]) -> list[dict]:
        ids = [int(k) for k in keys if k.isdecimal()]
        rows = db.all(
            "SELECT id, name, photo, source, price FROM listings"
            f" WHERE judged IS NOT NULL AND dropped = 0 AND id IN ({','.join('?' * len(ids))})",
            *ids,
        )
        found = []
        with db.tx() as c:
            rated = votes.groups(c, ids)
        for r in rows:
            group = rated.get(r["id"])
            if group is None:
                continue
            found.append(
                {
                    "key": r["id"],
                    "name": r["name"],
                    "url": f"/listing/{r['id']}",
                    "photo": f"/img/{r['photo']}" if r["photo"] else "",
                    "facts": " · ".join(x for x in (r["source"], r["price"]) if x),
                    "rating": (group.vote or {}).get("rating", ""),
                    "version": group.version,
                }
            )
        return found

    def rate(key: str, rating: str, seen: int | None):
        if not key.isdecimal() or not votes.shown(db, int(key)):
            return None
        changed = votes.change(db, int(key), rating, seen)
        if not changed:
            return None
        before, after = changed
        return (before.vote or {}).get("rating", ""), after.version

    return items, rate


def piece_path(request: Request) -> str:
    """An item link keeps only its list filters, never a caller-supplied destination."""
    key = quote(request.path_params["item_id"], safe="")
    return pages.href(f"/item/{key}", pages.list_filters(request, SHELF_FILTERS))


def start_cut_off(db: DB) -> bool:
    """Whether the latest sweep is one a start-up began and a restart then cut off."""
    last = db.one("SELECT status, trigger FROM runs ORDER BY id DESC LIMIT 1")
    return bool(last and last["status"] == "interrupted" and last["trigger"] == "start")


def create_app(s: Settings, opened: DB | None = None, start_scheduler: bool = False) -> FastAPI:
    db = opened or open_db(s.common.db_path)
    app = FastAPI(
        title="okimono",
        docs_url=None,
        redoc_url=None,
        # No login here, so no CSRF cookie: a write another site made the browser send is refused.
        dependencies=[Depends(guard.same_origin)],
    )
    hosts = guard.allowed_hosts(s.allowed_hosts, s.common.public_url)
    guard.warn_if_open(hosts, setting="OKIMONO_ALLOWED_HOSTS")
    app.add_middleware(guard.HostGuard, hosts=hosts)
    design.mount(app)
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters.update(
        gbp=views.gbp,
        price=views.price,
        maker_line=views.maker_line,
        seller=views.seller,
        state_word=views.state_word,
        piece_words=collection.words,
        card_words=views.card_words,
        parcel_line=views.parcel_line,
    )
    tpl.env.globals.update(
        NO_PHOTOS=views.NO_PHOTOS, NEW_GROUPS=views.NEW_GROUPS, REASONS=list(votes.REASONS.items())
    )
    pages.register(tpl.env, "okimono", TABS, tz=s.common.timezone)
    pages.errors(
        app,
        tpl,
        version=s.common.version,
        forms={
            "/import": ("Back to Runs", "/runs"),
            "/item/{item_id}/photo": lambda req: (
                "Choose another photo",
                piece_path(req) + "#photo",
            ),
            "/profile": ("Back to Likes", "/profile"),
            "/listing/{listing_id}/vote": lambda req: (
                "Review the listing",
                "/listing/" + quote(str(req.path_params["listing_id"]), safe=""),
            ),
        },
    )

    def mail_tone(row) -> str | None:
        """A sweep whose mail failed is a failure to the owner, whatever it read."""
        return "bad" if row is not None and (row["alerts"] or "").startswith("failed") else None

    def sweep_item() -> tuple[str, str]:
        last = db.one("SELECT * FROM runs WHERE finished IS NOT NULL ORDER BY id DESC")
        return pages.run_item(
            last,
            runs.busy(db),
            "Shops checked",
            "Sweeping now",
            "Shops not checked yet",
            tone=mail_tone(last),
        )

    def base(nav: str) -> dict:
        return {
            "nav": nav,
            "version": s.common.version,
            "sweep_item": sweep_item(),
            "counts": {"orders": len(collection.find(db, show="open")) or None},
        }

    def page(request: Request, name: str, nav: str, *, status_code: int = 200, **ctx):
        return tpl.TemplateResponse(request, name, base(nav) | ctx, status_code=status_code)

    @app.get("/", response_class=HTMLResponse)
    def shelf(request: Request, show: str = "", franchise: str = "", vendor: str = "", q: str = ""):
        items = collection.find(db, show, franchise, vendor, q.strip())
        choices = views.shelf_filters(db)
        total, note = views.paid(items)
        return page(
            request,
            "shelf.html",
            "shelf",
            items=items,
            total=total,
            note=note,
            f={"show": show, "franchise": franchise, "vendor": vendor, "q": q.strip()},
            choices=choices,
            empty=db.one("SELECT 1 FROM collection LIMIT 1") is None,
        )

    @app.get("/orders", response_class=HTMLResponse)
    def orders(request: Request):
        by_state = views.orders(db)
        items = [i for group in by_state.values() for i in group]
        return page(
            request,
            "orders.html",
            "orders",
            by_state=by_state,
            count=len(items),
            total=views.paid(items)[0],
        )

    @app.get("/item/{item_id}", response_class=HTMLResponse)
    def item(request: Request, item_id: str):
        filters = pages.list_filters(request, SHELF_FILTERS)
        back = pages.href("/", filters)
        found = next((i for i in collection.find(db) if i["id"] == item_id), None)
        if not found:
            raise pages.not_found("Piece not found", "Open the Collection", back)
        return page(
            request,
            "item.html",
            "shelf",
            i=found,
            back=back + "#piece-" + quote(item_id, safe=""),
            upload=pages.href(f"/item/{quote(item_id, safe='')}/photo", filters),
            facts=views.piece_facts(found, s.common.timezone),
        )

    @app.get("/new", response_class=HTMLResponse)
    def new(request: Request, q: str = ""):
        cards = views.new_cards(db, q)
        return page(
            request,
            "new.html",
            "new",
            picks=cards["picks"],
            rest=cards["other"],
            waiting=views.waiting(db),
            q=q.strip(),
        )

    @app.get("/today", response_class=HTMLResponse)
    def today(request: Request):
        mail = views.last_mail_cards(db)
        return page(
            request, "new.html", "new", picks=mail["picks"], rest=mail["other"], mailed=mail["at"]
        )

    @app.post("/listing/{listing_id}/vote")
    def vote(
        listing_id: int,
        rating: str = Form(""),
        back: str = Form("", alias="return"),
        version: int | None = Form(None),
    ):
        if not votes.shown(db, listing_id):
            raise pages.not_found("Listing not found", "Open New", "/new")
        try:
            if not votes.change(db, listing_id, rating, version, toggle=True):
                raise pages.not_found("Listing not found", "Open New", "/new")
        except verdict.Stale as e:
            raise HTTPException(409, "The rating changed. Reload the listing.") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        # Back to the card that was rated on the list, or to the listing's own page.
        target = f"/today#l{listing_id}" if back == "/today" else f"/listing/{listing_id}"
        return RedirectResponse(target, status_code=303)

    @app.get("/listing/{listing_id}", response_class=HTMLResponse)
    def listing(request: Request, listing_id: int):
        shown = views.listing(db, s, listing_id)
        if shown is None:
            raise pages.not_found("Listing not found", "Open New", "/new")
        return page(request, "listing.html", "new", **shown)

    @app.get("/profile", response_class=HTMLResponse)
    def profile_page(request: Request, saved: str = "", stale: str = ""):
        return show_profile(request, saved, stale)

    def show_profile(request: Request, saved="", stale="", draft=None):
        # Use the same snapshot for the editable fields and their conditional-write token.
        raw = db.get(profile.KEY, {})
        prof = profile.clean(raw)
        owned = collection.owned_counts(db)
        names = list(dict.fromkeys(list(prof["franchises"]) + list(prof["characters"])))
        return page(
            request,
            "profile.html",
            "profile",
            p=prof,
            owned=owned,
            names=names,
            notices=(
                [("bad", "Your edits were not saved because Likes changed elsewhere.")]
                if draft is not None
                else [n for n, on in ((("warn", STALE), stale), (("ok", SAVED), saved)) if on]
            ),
            seen=profile.version(raw),
            status_code=409 if draft is not None else 200,
            draft=draft,
        )

    @app.post("/profile")
    async def profile_save(request: Request):
        form = await request.form()
        if pages.browser_form(request) and any(
            not isinstance(v, str) for _, v in form.multi_items()
        ):
            raise HTTPException(422, "Likes only accepts text")
        chars = {}
        for name, value in form.multi_items():
            if name.startswith("chars:") and isinstance(value, str):
                chars[name[6:]] = value
        added = str(form.get("add_franchise", "")).strip()
        if added and added not in chars:
            chars[added] = str(form.get("add_characters", ""))
        try:
            profile.edit(
                db,
                str(form.get("seen", "")),
                chars,
                str(form.get("never", "")),
                str(form.get("notes", "")),
            )
        except profile.Stale:
            if pages.browser_form(request):
                # Keep both new-entry fields even when the franchise already exists.
                labels = {
                    "add_franchise": "Add a franchise",
                    "add_characters": "Its characters",
                    "never": "Never",
                    "notes": "Notes",
                }
                draft = [
                    (labels.get(k, k.removeprefix("chars:")), v)
                    for k, v in form.multi_items()
                    if k in labels or k.startswith("chars:")
                ]
                return show_profile(request, draft=draft)
            return RedirectResponse("/profile?stale=1", status_code=303)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return RedirectResponse("/profile?saved=1", status_code=303)

    def runs_context(_request: Request) -> dict:
        return base("runs") | {
            "last_mail": sweep.last_mail(db),
            "held": db.get(sweep.HELD, []),
            "stored": {
                "collection": db.one("SELECT COUNT(*) n FROM collection")["n"],
                "listings": db.one("SELECT COUNT(*) n FROM listings")["n"],
            },
        }

    pages.runs_page(
        app,
        tpl,
        db=db,
        # The mail's outcome, as the old Log showed it beside each sweep.
        columns=[("Mail", lambda r: r["alerts"] or "")],
        schedule=s.schedule,
        tz=s.common.timezone,
        tone=mail_tone,
        template="runs.html",
        context=runs_context,
    )

    pages.notifications_page(app, tpl, db=db)
    people.mount(
        app,
        tpl,
        db=db,
        common=s.common,
        default=True,  # everybody gets the mail until they turn it off
        context=lambda _request: base("settings"),
    )

    @app.get("/log")
    def old_log(request: Request):
        query = request.url.query
        return RedirectResponse("/runs" + (f"?{query}" if query else ""), status_code=301)

    def start(trigger: str) -> bool | str:
        """Run now, from the page and the phone: the sweep takes the lock itself."""
        return runs.begin(db, lambda t: bool(sweep.run(db, s, t)), trigger)

    pages.run_now(app, start=start)

    def fetch_photos(trigger: str) -> None:
        """Fetch the photos still owed, one at a time: a load of links returns at once. Each try
        is recorded before its fetch. A link a start has tried is not tried by the next start:
        another load of links tries it again."""
        with PHOTOS:
            owed = db.all(
                "SELECT id, url FROM piece_photos WHERE url != '' AND fetched != url"
                " AND (? != 'start' OR attempt != 'start')",
                trigger,
            )
            for r in owed:
                with db.tx() as c:
                    tried = c.execute(
                        "UPDATE piece_photos SET attempt = ? WHERE id = ? AND url = ?"
                        " AND fetched != url AND (? != 'start' OR attempt != 'start')",
                        (trigger, r["id"], r["url"], trigger),
                    )
                    if not tried.rowcount:
                        continue
                name = images.download(r["url"], s.img_dir, referer=r["url"])
                if name:
                    db.run(
                        "UPDATE piece_photos SET photo = ?, fetched = url, attempt = ''"
                        " WHERE id = ? AND url = ? AND fetched != url",
                        name,
                        r["id"],
                        r["url"],
                    )

    @app.post("/item/{item_id}/photo")
    async def item_photo(request: Request, item_id: str, file: UploadFile | None = None):
        if db.one("SELECT 1 FROM collection WHERE id = ?", item_id) is None:
            if pages.browser_form(request):
                back = pages.href("/", pages.list_filters(request, SHELF_FILTERS))
                raise pages.not_found("Piece not found", "Open the Collection", back)
            raise HTTPException(404)
        if file is None:
            if pages.browser_form(request):
                raise HTTPException(400, "no file")
            raise HTTPException(404)
        raw = await file.read(collection.PHOTO_UPLOAD + 1)
        if len(raw) > collection.PHOTO_UPLOAD:
            raise HTTPException(413, "file too large")
        try:
            collection.set_photo(db, item_id, sweep.full(raw, s.img_dir))
        except ValueError as e:
            raise HTTPException(400, "not an image") from e
        return RedirectResponse(piece_path(request), status_code=303)

    @app.get("/mail", response_class=HTMLResponse)
    def last_mail():
        m = sweep.last_mail(db)
        if not m:
            raise pages.not_found("No email on record", "Open Runs", "/runs")
        return HTMLResponse(m["html"])

    # 0.4.8 opened a mail's rate link; 0.4.11 is the first built to open the other one too.
    sweep.mail.open_page(app, tpl, db=db, since="0.4.11")
    act, undo = mail_rate(db)
    pages.mail_action(app, tpl, db=db, path=sweep.MAIL_RATE, act=act, undo=undo)
    items, rate = rate_page(db)
    verdict.rate_page(
        app,
        tpl,
        db=db,
        path=sweep.RATE_PAGE,
        items=items,
        rate=rate,
        title="Rate these listings",
        context=lambda _r: base("new"),
    )

    @app.post("/import")
    async def import_data(kind: str = Form(...), file: UploadFile | None = None):
        if file is None:
            raise HTTPException(400, "no file")
        raw = await file.read(MAX_UPLOAD + 1)
        if len(raw) > MAX_UPLOAD:
            raise HTTPException(413, "file too large")

        def load() -> None:
            data = json.loads(raw)
            if kind == "collection":
                collection.replace(db, data)
            elif kind == "photos":
                collection.photo_links(db, data)
                threading.Thread(target=fetch_photos, args=("load",), daemon=True).start()
            elif kind == "profile" and isinstance(data, dict):
                profile.save(db, data)
            else:
                raise ValueError("unknown kind")

        try:
            await run_in_threadpool(load)  # a large file must not hold up other requests
        except ValueError as e:  # JSONDecodeError is one
            raise HTTPException(400, f"not loaded: {type(e).__name__}") from e
        return RedirectResponse("/runs", status_code=303)

    # Every name comes from images.store, so it is the hash of its content and never reused.
    images.mount(app, s.img_dir)

    # The alert reads this gauge: a sweep counts only when it read listings, the model
    # answered, and its mail neither failed nor was switched off with listings waiting.
    delivered = runs.DELIVERED + " AND alerts NOT LIKE 'failed%' AND alerts != 'off'"
    metrics.mount(
        app,
        "okimono",
        s.common.version,
        lambda: runs.last_success(db, delivered),
        lambda: {
            "listings": db.one("SELECT COUNT(*) n FROM listings")["n"],
            "unjudged_listings": db.one(
                "SELECT COUNT(*) n FROM listings l JOIN seen_sources b ON b.source = l.source"
                " WHERE l.judged IS NULL AND NOT EXISTS (SELECT 1 FROM seen x"
                " WHERE x.source = l.source AND x.key = l.key)"
            )["n"],
        },
        db=db,
        schedule=s.schedule,
        tz=s.common.timezone,
    )

    phone.mount(app, db, s, start, delivered)

    if start_scheduler:
        # Photos owed from a load that a restart cut short.
        threading.Thread(target=fetch_photos, args=("start",), daemon=True).start()
        scheduler.start(s.schedule, s.common.timezone, lambda: sweep.run(db, s), "sweep")
        missed = scheduler.missed(s.schedule, s.common.timezone, runs.last_started(db))
        if missed and not start_cut_off(db):
            # A fresh volume, or a restart that cost the last scheduled sweep: run it now, not
            # at the next scheduled time, so one badly timed deploy does not lose a day. Once
            # only: when that sweep is cut off too, the next one is the schedule's.
            threading.Thread(target=sweep.run, args=(db, s, "start"), daemon=True).start()
    return app
