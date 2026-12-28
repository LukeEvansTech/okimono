"""One alert for a mail's picks: the channels and the phones."""

from __future__ import annotations

import logging

from fieldkit import notify
from fieldkit.config import Common
from fieldkit.db import DB

log = logging.getLogger(__name__)


def send(db: DB, c: Common, picks: list[dict]) -> str:
    """What ``notify.send`` says."""
    path = c.link(f"/listing/{picks[0]['id']}")
    first, more = picks[0], len(picks) - 1
    title, body, button = notify.compose(
        "New for you",
        first["name"],
        [first["price"], first["source"], f"{more} more" if more else ""],
        "listing",
    )
    # One call: the channels, then the phones (off unless APNS_* is set), then the
    # history. The answer is the channels' alone.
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
    return pushed
