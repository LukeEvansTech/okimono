# okimono agent guide

Single-user app: a statue and garage-kit collection, and a collector of new shop listings. `README.md` covers what it does and how to run it; this file
holds what the code does not say.

- Pipeline: `okimono/sweep.py` `run()` (sources, store, new since last time, rules, model, mail and
  alert, then mark seen). Rules: `profile.py`. Model prompts and verdict parsing: `judge.py`.
  The collection: `collection.py`. Sources: `sources.py`. Pages: `web.py` and `templates/`.
  Luke's own ratings of listings: `votes.py`.
  The Reports page's queries: `reports.py`, drawn by fieldkit's `reports`, which sends the same
  sections at `/api/v1/reports`.
  The phone's JSON under `/api/v1`: `phone.py`. What a page shows and its words live once in
  `views.py`, read by the pages and the JSON alike; `tests/fixtures/phone/` holds the recorded
  answers the iPhone app decodes. The scheduler, storage
  helpers, collectors, pieces' photos (`photos`), mail and metrics come from `fieldkit`; change them there, not here.
- Deployed on the talos-cluster (`kubernetes/apps/custom/okimono`), which alerts on
  `okimono_last_success_timestamp_seconds` from `GET /metrics`. The cluster runs the image of the
  latest `v*` tag: a merge to `main` deploys nothing until a tag is pushed and the pin is bumped.
- Before pushing: `python -m pytest -q`, then black, isort, flake8, pylint, ruff and mypy with
  the configs in `.github/linters/`.

## Different on purpose

Where the app departs from the shared spec (fieldkit `APP.md`), and why:

- **Three commands of its own**, beside `serve`, `sweep` and `push-test`: `backlog` (judge and
  mail what a shop already listed before the watch began), `twins` (pair up stored listings two
  shops list) and `load` (the collection and the likes, which are never in the repository).
- **The Collection grid is the app's own cell**, not the shared picture grid: a piece shows its
  number, date, maker, seller, price and state, and the shared cell holds one caption.

## Review rules

- **Mark sent only after the send succeeded.** `seen.commit` runs after `deliver` returned
  `sent`, and only for what that sweep read. When nobody has opted in to the email
  (`people.NOBODY`), it runs unless the phone alert was tried and reached nobody.
- **A failed fetch is not an empty one.** A source that failed is recorded in `run_sources` and
  skipped; nothing is retired or marked on a failed read.
- **A sweep that read nothing is not a success.** `/metrics` counts a run only when it read
  listings and its mail did not fail.
- **The first sweep is a baseline.** So is the first read of a source added later. Baseline
  listings are never announced by a sweep; `python -m okimono backlog` judges them on request and
  mails only the picks.
- **A refused source may be worked around** (owner's decision, 2026-12-13):
  a browser's handshake or User-Agent, a rendered browser, proxy rotation and captcha solving
  are all allowed for a source that refuses a plain fetch. Use the lightest one that works. A
  source that stays blocked is recorded as failed and shown on the Runs page.
- **Every scheduled pipeline has two alerts.** The cluster alerts on the age of its last success,
  not on errors or liveness. The app itself sends `Problem: the sweep crashed` when a sweep
  raises and a quiet `Problem: the sweep failed` when every shop failed, once until a sweep
  works; a mail that could not be sent sends `Problem: the mail failed`, once until one goes out.
  Each says why at once; the cluster's alert is the net under them.
- **Nothing unjudged is shown.** A listing has a page, a place on New and a place in the mail
  only once the model has answered and did not drop it. A listing the model did not answer for
  is not marked seen; a keyword hit hides a listing before any model call.
- **A sweep takes up a bounded part of what waits.** `queued.py` reads at most `OKIMONO_JUDGE_CAP`
  waiting listings and as many renamed ones per shop, besides those on the page read, the longest
  waiting first. One taken up and not settled goes to the back (`listings.queued`); one over the
  cap keeps its place. When more wait than the cap covers, those waiting `queued.LONG_DAYS` get up
  to half of the calls (rounded up) before what matches the likes. The Runs page counts the waiting
  listings not taken up, but not the renamed ones.
- **What Luke owns, paid and likes is not in this repository.** It is loaded into the database
  (`python -m okimono load`, or the Runs page). Tests use made-up records only.
- **A rating is Luke's, and only of what is shown.** `votes` holds one per listing: good, or
  bad, with reasons from `votes.REASONS` or none (the phone's swipe and the viewer's Bad give none). The page's
  buttons toggle, the phone sets the end state, and both refuse a listing with no page.
  `votes.change` checks the displayed group version and writes the whole group atomically.
  Every write goes through fieldkit's `verdict.put` on the `votes` table (`rev` is its
  version; a cleared rating leaves the row with a NULL rating, so read with
  `rating IS NOT NULL`).
  A statue rated bad is left out of New and Today, page and phone (`views._cards`): rating it
  bad puts it away, and clearing the rating on its own page brings it back. The
  judge is shown the latest `PROMPT_CAP` as examples: they move `like` by one at most and
  never change `drop`. Today (`/today`) is the last mail's listings with the buttons, and
  the page `/` opens until Settings says otherwise; the Collection is at `/collection`.
  Today and New each open in one of four views (`web.BROWSE`: Viewer, Photos, Cards, List),
  chosen on Settings. The viewer's Good and Bad send the statue's place (`at`), and the
  vote route goes back to it. Nothing is
  rated in the mail itself: its one button, Open in Okimono, goes to the signed page `/rate`
  (`sweep.rate_link`) from fieldkit's `verdict.rate_page` (`web.rate_page`): Good or Bad per
  statue, a second press takes it off. On iPhone and iPad the web page offers a
  button for `okimono://rate`, whose
  screen reads and presses through `/api/v1/rate`, served by the same call. A mail with no
  listings opens New instead, through fieldkit's `/open`. `/mail/rate` (`web.mail_rate`) only
  serves the Good and Bad links in mails sent before 2026-12-15; remove it after 2027-01-15.
- **Reports count what is kept, and say what they cover.** A piece counts while it is on the
  shelf or on order; a cancelled or refunded order is in one tile only. A section with only part
  of the data (no price, no date, no franchise) says how much in its note, and a bar says
  "2 of 3 pieces". What was paid for an order may be a deposit, so only the shelf's prices are
  spread into bands. A shop's first read is left out of the weekly count. Nothing there implies
  a market value or a listing's price history: neither is stored.
- **The phone's New badge counts what was not looked at.** `listings.seen` holds when the phone
  first reported a listing (`POST /api/v1/new/seen`); a statue counts as unseen only while none of
  its listings was seen and it has no rating, and looking removes nothing from New.
- **The mail does not report on the sweep.** No shop status, nothing about the model or what is
  held over: the Runs page has the shops per run and, from `sweep.HELD`, what the last sweep held.
- **Photos lose the white bars shops pad them with.** `sweep.unbar(name, img_dir)` returns the
  stored name, or a new copy with equal white side bars cut (top and bottom ones painted black
  on a landscape, as the phone crops to 4:5); a name is a hash of the content, so pixels never
  change under one. `photo` and `fill_detail` call it; it can be run over old photos.
- **Shop text is data.** Descriptions are stored as plain text and prompts say to ignore
  instructions in them; a model answer is used only when it has the asked-for shape.
- **One statue, many shops.** `okimono/twins.py` groups listings from different shops through
  `listings.twin_of` (the first listing's ID; NULL on the first). A photo fingerprint
  (`photo_hash`, a difference hash, at most `MAX_BITS` apart; one shared by more than four
  listings of any kind, picks or not, is a placeholder and links nothing) links with no
  question; otherwise a name match plus the model's yes on both
  photos. Names match when they read alike (`alike`), or, asked after those, when they name the same
  studio and share one more word (`few`): shops word one statue differently. Every listing in the mail is compared, the picks first, so a pair that is not for Luke
  is still one card. No photo, no model or no answer means not the same: both are shown. A group shows
  only its judged, undropped members, and a new shop's listing of a statue already mailed is
  mailed, as a pick when the statue is one: a new shop is a new chance to buy it. Picks are compared for `RECENT_DAYS` after they were first seen, whether
  or not the shop's latest read still shows them. The sweep and the backlog group before they
  mail. `OKIMONO_TWIN_CAP` bounds the questions, counting every call tried (a timeout too); it and
  three failed calls in a row end the new questions for the pass, and photo matches and stored
  answers still apply. `twin_links` records each link (the pair, 'photo' or 'model', and the fingerprint of a
  photo link) and `twin_of` is worked out from it (`regroup`): a photo link is undone when its
  picture later turns out to be a placeholder, a model link and the rest of its group are not.
  Links and `twin_of` change in one transaction (`link`, `unlink_placeholders`), and every start
  works `twin_of` out again. Creating `twin_links` and keeping any older groups as confirmed
  happen in one transaction. An existing table is authoritative even when empty. The sweep groups after the
  rechecks (see the steps at the top of `_run`), and a statue held over the mail limit keeps
  every listing unseen. A card is stood for
  by its earliest judged, undropped member.

## Tell fieldkit what you build

When a change adds or alters something that does not come from fieldkit (a page part, a mail
part, a helper, an API shape, an alert, how a scheduled run behaves; on the phone a view, a
modifier or a setting), open an issue before you merge:

- server or web or mail: `gh issue create -R LukeEvansTech/fieldkit --label from-app`
- phone: `gh issue create -R LukeEvansTech/fieldkit-ios --label from-app`

Title: `<app>: <what it is>`. Body: what it does, the pull request, and which other apps could
use it. Do not wait for an answer; merge as usual.

fieldkit is a public repository: no personal data, prices, customer names or cluster internals
in the issue.

Not needed for wording, prompts, sources, version pins, or a fix inside logic only this app has.
