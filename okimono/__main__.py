"""okimono command line.

python -m okimono serve                         # web UI on :8080 plus the scheduled sweeps
python -m okimono sweep [--no-notify]           # one sweep now
python -m okimono push-test                     # one test alert to every registered phone
python -m okimono push-forget DEVICE            # remove one phone by prefix
python -m okimono push-forget-account -- ACCOUNT  # remove every phone of one account
python -m okimono resend                        # the last mail again, as it looks now; writes nothing
python -m okimono sweep --sample N              # judge the N newest per shop; no mail, nothing marked
python -m okimono backlog [--cap N] [--no-notify]  # judge what a baseline stored; mail the picks
python -m okimono twins [--cap N]               # link stored listings that are the same statue
python -m okimono load collection|profile FILE  # replace the collection or the likes from JSON
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from fieldkit import logs, people, push
from fieldkit.db import DB

from . import accounts, collection, config, profile, sweep, views
from .db import open_db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="okimono")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("push-forget").add_argument("device")
    # no -h and any number of values: argparse would repeat an account it refused
    sub.add_parser("push-forget-account", add_help=False).add_argument("account", nargs="*")
    sub.add_parser("push-test")
    sub.add_parser("resend")
    sw = sub.add_parser("sweep")
    sw.add_argument("--no-notify", action="store_true")
    sw.add_argument("--sample", type=int, default=0)
    bl = sub.add_parser("backlog")
    bl.add_argument("--cap", type=int, default=0)
    bl.add_argument("--no-notify", action="store_true")
    tw = sub.add_parser("twins")
    tw.add_argument("--cap", type=int, default=0)
    ld = sub.add_parser("load")
    ld.add_argument("kind", choices=["collection", "profile"])
    ld.add_argument("file", type=Path)
    a, unknown = ap.parse_known_args(argv)
    if a.cmd == "push-forget-account" and (unknown or not one_account(a.account)):
        print("failed: expected one exact account after --")
        return 1
    if unknown:
        ap.error(f"unrecognized arguments: {' '.join(unknown)}")
    logs.setup()
    s = config.load()
    db = open_db(s.common.db_path)

    if a.cmd == "serve":
        import uvicorn  # pylint: disable=import-outside-toplevel

        from .web import create_app  # pylint: disable=import-outside-toplevel

        app = create_app(s, db, start_scheduler=True)
        port = int(os.environ.get("PORT", "8080"))
        uvicorn.run(app, host=s.bind_address, port=port, log_config=None)
        return 0
    if a.cmd == "push-forget":
        said = push.forget_device(db, a.device)
        print(said)
        return 0 if said == "removed" else 1
    if a.cmd == "push-forget-account":
        print(f"removed {push.forget_account(db, a.account[0])}")
        return 0
    if a.cmd == "push-test":
        return push_test(db, s)
    if a.cmd == "resend":
        return resend(db, s)
    if a.cmd == "load":
        data = json.loads(a.file.read_text(encoding="utf-8"))
        if a.kind == "collection":
            print(f"{collection.replace(db, data)} pieces loaded")
        else:
            profile.save(db, data)
            print("likes loaded")
        return 0
    if a.cmd == "backlog":
        done = sweep.backlog(db, s, a.cap or s.judge_cap, notify_on=not a.no_notify)
        print(done)
        return 1 if "failed" in done else 0
    if a.cmd == "twins":
        done = sweep.pair_up(db, s, a.cap or s.twin_cap)
        print(done)
        return 1 if "failed" in done else 0
    run_id = sweep.run(db, s, trigger="cli", notify_on=not a.no_notify, sample=a.sample)
    row = db.one("SELECT status, alerts FROM runs WHERE id = ?", run_id)
    if row is None or row["status"] not in ("success", "partial"):
        return 1
    return 1 if row["alerts"].startswith("failed") else 0


def one_account(given: list[str]) -> bool:
    return len(given) == 1 and accounts.exact(given[0])


def push_test(db: DB, s: config.Settings) -> int:
    """0 when every phone took the alert, or none is registered."""
    with db.tx() as c:
        c.executescript(push.SCHEMA)  # the table the phone's first registration would make
    results = push.test(db, s.common)
    if not results and not db.all("SELECT 1 FROM fk_devices LIMIT 1"):
        print("No devices registered.")
        return 0
    print(push.report(results))
    return 0 if results and all(r.status == 200 for r in results) else 1


def resend(db: DB, s: config.Settings) -> int:
    """The last mail again, in today's layout, to whoever gets it now, its subject marked
    "(resent)": its listings as Today shows them (one per statue, none rated bad). It writes
    nothing: no run, no listing marked mailed, no new last mail, no alert, no history line.
    0 when the mail server took it."""
    m = db.get(sweep.LAST_MAIL, None)
    cards = views.last_mail_cards(db)
    picks, rest = cards["picks"], cards["other"]
    c = people.addressed(db, s.common)
    if not m or not picks + rest:
        print("No mail to resend.")
        return 1
    if not c.mail_on:
        print("Mail is off.")
        return 1
    subject = f"{m['subject']} (resent)"
    heading = f"{len(picks)} for you, {len(rest)} other new"
    html, text, photos, _ = sweep.render(
        s,
        picks,
        rest,
        [],
        subject,
        heading,
        rate=sweep.rate_link(db, s, picks, rest),
    )
    to, frm = c.mail_to, c.mail_from
    result = sweep.mail.send(
        c.smtp_host, c.smtp_port, frm, to, subject, html, text, photos, "Okimono"
    )
    shops = sum(len(r["shops"]) > 1 for r in picks)
    print(f"{result}: {subject} ({shops} of {len(picks)} picks from several shops)")
    return 0 if result == "sent" else 1


if __name__ == "__main__":
    sys.exit(main())
