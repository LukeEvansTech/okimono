"""The whole name of a listing, checked before it is shortened for the page and the model."""

from __future__ import annotations

import hashlib
import json

from fieldkit import collect

from . import profile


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
