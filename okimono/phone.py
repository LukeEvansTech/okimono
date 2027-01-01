"""The phone's JSON under /api/v1: what the pages show, from the same reads and words
(``views``), and the pages' writes. Sign-in is the gateway's, as for the pages. Photos are the
pages' own ``/img/<name>``, sent as paths on this server."""

from __future__ import annotations

import threading
import time
from typing import Annotated, Any, Callable, Coroutine

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fieldkit import api, photos, runs, scheduler, uploads, verdict
from fieldkit.db import DB
from fieldkit.llm import LLM
from pydantic import Base64Bytes, BaseModel, Field
from starlette.requests import ClientDisconnect

from . import accounts, collection, profile, sources, sweep, views, votes
from .config import Settings

READING = "Reading the shop's page for more photos and what it says."
# Seconds before a shop's page that could not be read is tried again.
RETRY = 600
PHOTO_TOO_LARGE = "That photo is too large."


class Characters(BaseModel):
    name: str
    text: str


class LikesForm(BaseModel):
    seen: str
    characters: list[Characters]
    never: str
    notes: str


class VoteForm(BaseModel):
    rating: str
    reasons: list[str] = []
    # the version the phone read, when it sends one: a rating changed since is then refused
    version: int | None = None


class SeenForm(BaseModel):
    ids: list[Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]] = Field(
        max_length=views.NEW_LIMIT
    )


class PhotoForm(BaseModel):
    photo: Base64Bytes


def photo_room(limit: int) -> int:
    """The longest body a photo of ``limit`` bytes makes: base64 is four characters for every
    three bytes, the phone's JSON writes each "/" as two, and the object goes around it."""
    return 2 * 4 * -(-limit // 3) + 1024


class PhotoRoute(APIRoute):
    """A route whose body is refused once it is longer than any photo it would take.
    FastAPI reads and decodes a whole body before the route can look at its size."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def limited(request: Request) -> Response:
            try:
                raw = await uploads.read(
                    request, photo_room(collection.PHOTO_UPLOAD), PHOTO_TOO_LARGE
                )
            except ClientDisconnect as e:  # as FastAPI answers it, not as a crash
                raise HTTPException(400, "There was an error parsing the body") from e
            body = [{"type": "http.request", "body": raw, "more_body": False}]
            del raw  # held once, while the photo is decoded and stored

            async def receive() -> Any:
                return body.pop() if body else await request.receive()

            return await handle(Request(request.scope, receive))

        return limited


def reasons() -> list[dict[str, str]]:
    return [{"key": k, "word": w} for k, w in votes.REASONS.items()]


def photo(name: str) -> str | None:
    return f"/img/{name}" if name else None


def shop(r: dict) -> dict[str, Any]:
    return {
        "source": r["source"],
        "url": views.web_link(r["url"]),
        "price": views.price(r["price"]),
    }


def card(r: dict) -> dict[str, Any]:
    shops = r.get("shops") or [r]
    return {
        "id": r["id"],
        "name": r["name"],
        "source": r["source"],
        "price": views.price(r["price"]),
        "reason": r["reason"],
        "first_seen": api.iso(r["first_seen"]),
        "photo": photo(r["photo"]),
        "shops": [shop(x) for x in shops],
        "shops_word": f"{len(shops)} shops" if len(shops) > 1 else "",
        "vote": r.get("vote"),
        "vote_version": r["vote_version"],
    }


def piece(i: dict, tz: str = "UTC") -> dict[str, Any]:
    return {
        "id": i["id"],
        "item": i["item"],
        "line": views.maker_line(i),
        "seller": views.seller(i),
        "bought": views.bought(i, tz),
        "paid": views.gbp(i["gbp_paid"]),
        "state": views.state_word(i["state"]),
        "tone": "warn" if i["group"] == "open" else "plain",
        "photo": photo(i["photo"]),
    }


def window(rows: list[dict], page: int, shape: Callable[[dict], dict]) -> dict[str, Any]:
    """One page of a list the pages show whole."""
    start = (page - 1) * api.PER_PAGE
    chunk = [shape(r) for r in rows[start : start + api.PER_PAGE]]
    return api.paged(chunk, page, len(rows), api.PER_PAGE)


def likes(db: DB) -> dict[str, Any]:
    prof = profile.load(db)
    owned = collection.owned_counts(db)
    names = list(dict.fromkeys(list(prof["franchises"]) + list(prof["characters"])))
    return {
        "version": profile.current(db),
        "franchises": [
            {
                "name": n,
                "owned": owned.get(n, 0),
                "characters": prof["characters"].get(n, []),
                "text": ", ".join(prof["characters"].get(n, [])),
            }
            for n in names
        ],
        "never": prof["never"],
        "never_text": ", ".join(prof["never"]),
        "notes": prof["notes"],
        "notes_text": "\n".join(prof["notes"]),
    }


def mount(  # pylint: disable=too-many-locals
    app: FastAPI, db: DB, s: Settings, start: Callable[[str], bool | str], delivered: str
) -> None:
    api.mount(
        app,
        name="okimono",
        version=s.common.version,
        db=db,
        next_run=lambda: scheduler.next_time(s.schedule, s.common.timezone),
        delivered=delivered,
        common=s.common,
        device_account=accounts.signed_in if s.require_account else None,
        sources=sources.WATCH,
    )

    @app.get("/api/v1/new")
    def new_parts() -> dict[str, Any]:
        cards = views.new_cards(db)
        return {
            "groups": [
                {
                    "key": k,
                    "word": w,
                    "count": len(cards[k]),
                    "unseen": sum(views.unseen(c) for c in cards[k]),
                }
                for k, w in views.NEW_GROUPS.items()
            ],
            "waiting": views.waiting(db),
        }

    @app.post("/api/v1/new/seen")
    def new_seen(form: SeenForm) -> dict[str, Any]:
        # Each whole statue, hidden listings too; an unknown id matches nothing. In one update,
        # so a batch is marked whole or not at all.
        marks = ",".join("?" * len(form.ids))
        db.run(
            "UPDATE listings SET seen = ? WHERE seen IS NULL AND COALESCE(twin_of, id) IN"
            f" (SELECT COALESCE(twin_of, id) FROM listings WHERE id IN ({marks}))",
            runs.now(),
            *form.ids,
        )
        return new_parts()

    @app.get("/api/v1/new/{group}")
    def new_cards(request: Request, group: str, q: str = "") -> dict[str, Any]:
        page = api.page_number(request)
        if group not in views.NEW_GROUPS:
            raise api.Problem(404, "New has no part by that name.")
        return window(views.new_cards(db, q)[group], page, card)

    reading: set[int] = set()
    tried: dict[int, float] = {}
    lock = threading.Lock()

    def read_later(r: dict) -> bool:
        """Read the listing's own page off the request, one read a listing at a time; whether
        one is running. A read that left the page unread is not started again for ten minutes,
        so a phone that keeps asking cannot keep a shop busy."""
        lid = r["id"]
        with lock:
            if lid in reading:
                return True
            if sweep.detail_done(r) or time.monotonic() - tried.get(lid, -RETRY) < RETRY:
                return False
            reading.add(lid)
            tried[lid] = time.monotonic()

        def work() -> None:
            try:
                c = s.common
                sweep.fill_detail(db, s, LLM(c.llm_url, c.llm_key, c.llm_model), r)
            finally:
                with lock:
                    reading.discard(lid)

        threading.Thread(target=work, daemon=True).start()
        return True

    @app.get("/api/v1/listings/{listing_id}")
    def one_listing(listing_id: int) -> dict[str, Any]:
        row = db.one("SELECT * FROM listings WHERE id = ?", listing_id)
        # Before the read below, so a read that ends in between only costs one more ask.
        busy = bool(row) and votes.shown(db, listing_id) and read_later(dict(row))
        shown = views.listing(db, s, listing_id, wait=False)
        if shown is None:
            raise api.Problem(404, "No listing by that id, or it is no longer shown.")
        r = dict(shown["r"])
        group = "picks" if (r["liked"] or 0) >= 2 else "other"
        return card(r | shown) | {
            "reasons": reasons(),
            "url": views.web_link(r["url"]),
            "verdict": views.NEW_GROUPS[group],
            "facts": [{"label": k, "value": v} for k, v in shown["facts"]],
            "photos": [photo(p) for p in shown["photos"]],
            "photos_note": "" if shown["photos"] else views.NO_PHOTOS,
            # Not empty while the shop's page is being read: the phone asks again shortly.
            "reading": READING if busy else "",
            "text": [line for line in shown["text"].splitlines() if line.strip()],
            "tags": shown["tags"],
        }

    @app.get("/api/v1/hidden")
    def hidden() -> dict[str, Any]:
        return {"items": views.hidden(db)}

    @app.post("/api/v1/listings/{listing_id}/restore")
    def restore_listing(listing_id: int) -> dict[str, int]:
        if not sweep.restore(db, listing_id):
            raise api.Problem(409, "This listing has changed. Refresh Hidden listings.")
        return {"id": listing_id}

    @app.get("/api/v1/today")
    def today() -> dict[str, Any]:
        mail = views.last_mail_cards(db)
        return {
            "mailed": api.iso(mail["at"]) if mail["at"] else None,
            "reasons": reasons(),
            # New's two parts under the page's words, each holding what the mail had of it
            "groups": [
                {"key": k, "word": w, "items": [card(r) for r in mail[k]]}
                for k, w in views.NEW_GROUPS.items()
            ],
        }

    def save(listing_id: int, form: VoteForm) -> dict[str, Any]:
        try:
            done = votes.change(db, listing_id, form.rating, form.version, form.reasons)
        except ValueError as e:
            raise api.Problem(422, str(e)) from e
        except verdict.Stale as e:
            api.check_seen(form.version, e.current)
            raise
        if done:
            return done[1].answer()
        if (
            not form.rating and form.version is None
        ):  # unversioned legacy DELETE of a hidden listing
            votes.clear(db, listing_id)
            return {"vote": None}
        raise api.Problem(404, "No listing by that id, or it is no longer shown.")

    @app.put("/api/v1/listings/{listing_id}/vote")
    def save_vote(listing_id: int, form: VoteForm) -> dict[str, Any]:
        if not form.rating and form.version is None:
            raise api.Problem(422, "A rating is good or bad.")
        return save(listing_id, form)

    @app.delete("/api/v1/listings/{listing_id}/vote")
    def clear_vote(listing_id: int, version: int | None = None) -> dict[str, Any]:
        return save(listing_id, VoteForm(rating="", version=version))

    @app.get("/api/v1/shelf")
    def shelf(show: str = "", franchise: str = "", vendor: str = "", q: str = "") -> dict:
        items = collection.find(db, show, franchise, vendor, q.strip())
        total, note = views.paid(items)
        return {
            "loaded": db.one("SELECT 1 FROM collection LIMIT 1") is not None,
            "pieces": len(items),
            "paid": total,
            "paid_note": note,
            "filters": {
                k: [{"value": v, "word": w} for v, w in choices]
                for k, choices in views.shelf_filters(db).items()
            },
        }

    @app.get("/api/v1/collection")
    def pieces(
        request: Request, show: str = "", franchise: str = "", vendor: str = "", q: str = ""
    ) -> dict[str, Any]:
        page = api.page_number(request)
        tz = s.common.timezone
        return window(
            collection.find(db, show, franchise, vendor, q.strip()), page, lambda i: piece(i, tz)
        )

    @app.get("/api/v1/orders")
    def orders() -> dict[str, Any]:
        """The web's On order page: every open order, by state."""
        groups = views.orders(db)
        total, note = views.paid([i for items in groups.values() for i in items])
        tz = s.common.timezone
        return {
            "count": sum(map(len, groups.values())),
            "paid": total,
            "paid_note": note,
            "groups": [
                {"word": views.state_word(state), "items": [piece(i, tz) for i in items]}
                for state, items in groups.items()
            ],
        }

    def save_photo(piece_id: str, form: PhotoForm) -> dict[str, Any]:
        """Add or replace a piece's photo, as the web's own form does."""
        one_piece(piece_id)
        if len(form.photo) > collection.PHOTO_UPLOAD:
            raise api.Problem(413, PHOTO_TOO_LARGE)
        try:
            name = sweep.full(form.photo, s.img_dir)
        except ValueError as e:
            raise api.Problem(422, "That file is not a photo Okimono can read.") from e
        photos.give(db, piece_id, name)
        return one_piece(piece_id)

    app.router.add_api_route(
        "/api/v1/collection/{piece_id}/photo",
        save_photo,
        methods=["POST"],
        route_class_override=PhotoRoute,
    )

    @app.get("/api/v1/collection/{piece_id}")
    def one_piece(piece_id: str) -> dict[str, Any]:
        found = [i for i in collection.find(db) if i["id"] == piece_id]
        if not found:
            raise api.Problem(404, "No piece by that record id.")
        i = found[0]
        tz = s.common.timezone
        return piece(i, tz) | {
            "facts": [{"label": k, "value": v} for k, v, _ in views.piece_facts(i, tz)],
            "parcels": [views.parcel_line(p) for p in i["parcels"]],
            "notes": i["notes"],
        }

    @app.get("/api/v1/likes")
    def read_likes() -> dict[str, Any]:
        return likes(db)

    @app.put("/api/v1/likes")
    def save_likes(form: LikesForm) -> dict[str, Any]:
        try:
            profile.edit(
                db,
                form.seen,
                {c.name: c.text for c in form.characters},
                form.never,
                form.notes,
            )
        except profile.Stale as e:
            api.check_seen(form.seen, e.current)
        except ValueError as e:
            raise api.Problem(422, str(e)) from e
        return likes(db)

    @app.post("/api/v1/sweep")
    def sweep_now() -> JSONResponse:
        # The same start as the Runs page's button, so the two cannot start two sweeps.
        got = start("manual")
        if got == "failed":
            raise api.Problem(500, "The sweep stopped with an error.")
        if got is not True:
            raise api.Problem(422, "A sweep is already running.")
        return JSONResponse({"started": True}, status_code=202)
