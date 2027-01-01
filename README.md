# okimono

My statue and garage-kit collection, and a daily watch for new listings I might like.

- **Collection** and **On order**: what I own, what I paid, who from, and the orders still to
  chase. The records are built outside the app and loaded as one file; they live in the app's
  database, never in this repository.
- **Today**: the last email's listings, one photo at a time, with Good and Bad on the keys G and
  B. It is the home page until Settings says otherwise, and it and New can each open as a
  viewer, large photos, cards or a list.
- **New**: listings the shops added, judged against my likes by a model. A daily email carries
  the picks with photos; what each shop answered is on the Runs page. A day with nothing to show is silent, and
  a Monday with nothing says the watch still runs.
- **One card per statue**: when two shops list the same statue, even under different names, it
  is shown and mailed once, with every shop's price and link. The same photo in two shops is
  enough; otherwise a similar name, or the same maker and one more word in common, and the model, looking at both photos, decide. If it
  cannot say, both are shown. `python -m okimono twins` links the listings already stored.
- **Ratings**: every listing can be rated Good, or Bad with or without a reason. A listing rated Bad leaves New and Today. The email opens with
  one button, Open in Okimono: a page holding its listings, where each can be rated Good or Bad
  (a second press takes it off), or the same list in the app on an iPhone. The model reads the latest ratings as examples when it
  judges new listings.
- **A page per listing**: the shop's photos (up to 12, at up to 1600 pixels), with the scale,
  size, deposit and release date its description states.
- **Hidden listings** in the phone’s Settings lets you clear a Bad rating or restore a listing
  hidden by a later photo check. Restoring keeps only the original approved cover photo.
- **Likes**: the characters I collect per franchise and the ones I never want, edited in the app.
- **Reports**: what I paid by year, franchise, seller and maker, how the prices of the pieces on
  the shelf are spread, how many of each shop's listings were picks and how I rated them, and the
  new listings each week. The same figures are at `/api/v1/reports`, for the phone app to draw.

Each person turns the daily email on or off with "Opt in to newsletter" on the Settings page, here or in the
phone app. It goes to the address they sign in with. The gateway must send their account in
`X-Signed-In-Account` and that address in `X-Signed-In-Email`, and drop any copy the caller sent.
Everybody starts with it on, from the first time they open the app. An address in `OKIMONO_MAIL_TO` gets
the email even before its owner opens it.
With that setting empty, the email goes to whoever has it on.

Nothing sexualised is shown or mailed. Shops label some of it, so a keyword list hides those
before any model call; the model judges the rest from the photo and the title, and a listing it
did not answer for is held back until it does.

A log line at the end of each sweep counts the reads of product feeds and single products since the
app started, by size, and the reads stopped at the byte limit. It holds no address or content. Shops
read as a rendered page are not in it.

Built on [fieldkit](https://github.com/LukeEvansTech/fieldkit).

## Run it

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
python -m okimono load collection collection.json
python -m okimono load profile profile.json
python -m okimono sweep --sample 4    # judge the 4 newest per shop: no mail, nothing marked seen
python -m okimono sweep               # the first one is the baseline: stored, none of it announced
python -m okimono backlog --cap 400   # judge what the baseline stored; mail only the picks
python -m okimono twins --cap 40     # link stored listings that two shops list as one statue
python -m okimono push-test          # one test alert to every phone registered for alerts
python -m okimono serve
```

Settings are `OKIMONO_*` environment variables (`okimono/config.py` and fieldkit's `Common`).
The pages answer only to the host of `OKIMONO_PUBLIC_URL`, the names in `OKIMONO_ALLOWED_HOSTS`
(comma-separated) and localhost; with neither set any host is answered and a warning is logged.
`/health` and `/metrics` answer under any host. A write a browser says came from another site is
refused; a request with no browser headers (the phone app, a script) is not.
`OKIMONO_JUDGE_CAP` (80) is the most new listings one sweep judges. It is also the most waiting
listings a sweep takes up again from each shop's earlier reads, and the most renamed ones; the
rest wait for the next sweeps, the longest waiting first.
Without `OKIMONO_LLM_URL` nothing is judged, so nothing is shown. The shops without a product feed
need the `obscura` binary on `PATH`.
The "New for you" alert also goes to the phone app through Apple's push service once
`APNS_KEY_ID`, `APNS_TEAM_ID`, `APNS_PRIVATE_KEY_B64` and `APNS_TOPIC` are all set; it opens the
listing.

`serve` listens on `127.0.0.1`, so it answers on this machine only. `OKIMONO_BIND` sets
another IP address, and the container image sets it to `0.0.0.0`. The port is `PORT`, by
default 8080.

Okimono has no login. When listening beyond loopback, require a gateway that signs users in
and block direct access to the app port. This also applies when publishing the container port.

### Phones by account

By default, registration ignores the account header. Turning the setting off keeps existing
assignments, even if a phone registers again.
`APNS_REQUIRE_ACCOUNT=true` assigns each phone to the account in `X-Signed-In-Account` and
refuses a registration without exactly one valid value. Turn it on only when a trusted gateway is
the only way to reach the app, removes any `X-Signed-In-Account` the caller sent and sets it to
the verified `sub` of the sign-in. Anybody who can reach the app directly can claim any account.

To remove a person's phones, withdraw access at the gateway and end existing sessions or wait
for their tokens to expire. Otherwise a phone can register again. Run the first line and paste
the exact `sub` at the prompt, preserving case. Then run the second line.

```sh
IFS= read -r ACCOUNT
python -m okimono push-forget-account -- "$ACCOUNT"
```

Keep the quotes and `--` so shell punctuation and leading dashes stay literal. The command
prints only how many phones it removed and can be repeated. If it says `removed 0` when you
expected a phone, check the spelling. Signing out does not run it.

Phones registered before the setting was on have no account, so this command does not find them.
Each gets one when it next registers, on opening the app; remove any other with
`push-forget DEVICE`, using the characters `push-test` shows.

### Dependencies

After `uv pip compile requirements.in -o requirements.txt`, put the fieldkit tag back in
`requirements.txt`: the compiler writes the commit, and a commit is never offered an update.
