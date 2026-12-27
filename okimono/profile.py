"""What Luke collects, and the rules that run before the model is asked.

The profile is stored in the app's database (it names what he owns and likes, so it is not in
the repository). Rules are pure: a listing and a profile in, a verdict out.
"""

from __future__ import annotations

import hashlib
import json
import re

from fieldkit import collect
from fieldkit.db import DB

KEY = "profile"
# Shops label some sexualised statues; these words hide a listing before any model call.
EXCLUDE = [
    "r18",
    "r-18",
    "r 18",
    "18+",
    "nsfw",
    "sexy",
    "cast off",
    "cast-off",
    "castoff",
    "nude",
    "naked",
    "lingerie",
    "bikini",
    "swimsuit",
    "bunny girl",
    "hentai",
    "ecchi",
    "succubus",
]
EMPTY: dict = {
    "franchises": {},  # name -> how many owned
    "studios": {},  # name -> how many owned
    "aliases": {},  # franchise -> words a shop uses for it
    "characters": {},  # franchise -> liked characters
    "never": [],
    "first": [],  # franchises a mail lists first, in this order
    "exclude": EXCLUDE,
    "notes": [],
}


def clean(raw: dict) -> dict:
    """A profile with every part present and of the right shape; anything else is dropped."""
    out: dict = {}
    for k, default in EMPTY.items():
        v = raw.get(k)
        if isinstance(default, dict):
            v = v if isinstance(v, dict) else {}
            if k in ("franchises", "studios"):
                out[k] = {str(a): int(b) for a, b in v.items() if isinstance(b, (int, float))}
            else:
                out[k] = {str(a): _words(b) for a, b in v.items() if isinstance(b, list)}
        else:
            out[k] = _words(v) if isinstance(v, list) else list(default)
    return out


def _words(v: list) -> list[str]:
    out: list[str] = []
    for x in v:
        x = str(x).strip()
        if x and x not in out:
            out.append(x[:200])
    return out


def load(db: DB) -> dict:
    return clean(db.get(KEY, {}))


def save(db: DB, prof: dict) -> None:
    db.put(KEY, clean(prof))


def version(raw: object) -> str:
    """What a page or the phone sends back as ``seen`` with an edit."""
    return hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()[:16]


def keyword_version(prof: dict) -> str:
    return version([prof["exclude"], prof["never"]])


def name_allowed(name: str, check: str | None, prof: dict) -> bool | None:
    """Whether the full name passed. None means the shop must supply it again."""
    if check is None:  # a name at the limit may already have been shortened
        return True if len(name) < collect.MAX_NAME else None
    if not check:
        return True
    rules, _, result = check.partition(":")
    if rules != keyword_version(prof):
        return None
    if result == "excluded":
        return False
    return True if re.fullmatch("[0-9a-f]{64}", result) else None


def current(db: DB) -> str:
    return version(db.get(KEY, {}))


class Stale(Exception):
    """The likes changed since the form was loaded; ``current`` is their version now."""

    def __init__(self, now: str) -> None:
        super().__init__("stale")
        self.current = now


def edit(db: DB, seen: str, characters: dict[str, str], never: str, notes: str) -> str:
    """Save the likes form: characters per franchise and the never list (one per line or comma
    separated), notes one per line. Parts the form does not carry are kept; a franchise new to
    the likes is added with none owned. Refused with ``Stale`` unless the stored likes are still
    the ``seen`` version, checked and written in one transaction. Returns the new version."""
    names = {name.strip(): text for name, text in characters.items()}
    if "" in names:
        raise ValueError("A franchise needs a name.")
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT value FROM kv WHERE key = ?", (KEY,)).fetchone()
        raw = json.loads(row["value"]) if row else {}
        if seen != version(raw):
            raise Stale(version(raw))
        prof = clean(raw)
        known = set(prof["franchises"]) | set(prof["characters"])
        prof["never"] = lines(never)
        prof["notes"] = [x.strip() for x in notes.splitlines() if x.strip()]
        prof["characters"] = {name: lines(text) for name, text in names.items()}
        for name in prof["characters"]:
            if name not in known:
                prof["franchises"].setdefault(name, 0)
        new = clean(prof)
        c.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (KEY, json.dumps(new)),
        )
    return version(new)


def lines(text: str) -> list[str]:
    """A form field with one entry per line, or separated by commas."""
    return _words(re.split(r"[\n,]", text or ""))


def has(word: str, text: str) -> bool:
    """True if word (3+ characters) appears in text as a whole word, or with a plural s."""
    w = word.lower()
    return (
        len(w) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(w)}s?(?![a-z0-9])", text) is not None
    )


def rank(text: str, prof: dict) -> int:
    """Where a listing comes in a mail: the place in ``first`` of the first franchise there
    that its text names, by an alias or a liked character; after them all when it names none."""
    t = text.lower()
    for at, fr in enumerate(prof["first"]):
        words = prof["aliases"].get(fr, [fr]) + prof["characters"].get(fr, [])
        if any(has(w, t) for w in words):
            return at
    return len(prof["first"])


def score(name: str, tags: list[str], url: str, prof: dict) -> tuple[int, list[str]]:
    """(score, reasons). -1 hides the listing. A liked character outranks a franchise-only
    match; a franchise with a character list scores low when none of them is named."""
    t = " ".join([name, " ".join(tags), url]).lower()
    if any(has(x, t) for x in prof["exclude"]) or any(has(n, t) for n in prof["never"]):
        return -1, []
    s, why = 0, []
    for fr, n in prof["franchises"].items():
        chars = prof["characters"].get(fr, [])
        hit = [c for c in chars if has(c, t)]
        if hit or any(has(a, t) for a in prof["aliases"].get(fr, [fr])):
            if hit:
                s += 30 + n
                why.append(f"{hit[0]} · {fr} ({n} owned)")
            elif not chars:
                s += 10 + n
                why.append(f"{fr} ({n} owned)")
            else:
                s += 2
                why.append(f"{fr}, not a character on your list")
            break
    for st, n in prof["studios"].items():
        if has(st, t):
            s += 5 + n
            why.append(f"{st} ({n} owned)")
            break
    return s, why
