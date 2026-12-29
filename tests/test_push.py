"""Alerts on the phone app: the device routes, the sweep's push, push-test and the phone fixture.
Every name and number here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import datetime as dt
import functools
import json
from pathlib import Path

import httpx
import pytest
import test_app
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from fieldkit import notify, push
from okimono import __main__ as cli
from okimono import config, sweep
from okimono.web import create_app

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "phone" / "push_listing.json"
TOKEN = "ab" * 32
env = test_app.env  # the shops, the model and the mail stubbed
SEND = notify.send  # the real one: the env fixture stubs it for the other test files
APNS = ("APNS_KEY_ID", "APNS_TEAM_ID", "APNS_TOPIC", "APNS_PRIVATE_KEY", "APNS_PRIVATE_KEY_B64")


class Apple:
    """Apple's push service as a mock transport: records each request, answers ``status``."""

    def __init__(self, status=200):
        self.status, self.requests = status, []

    def __call__(self, request):
        self.requests.append(request)
        body = {} if self.status == 200 else {"reason": "BadTopic"}
        return httpx.Response(self.status, json=body)


def setup(env, monkeypatch, apns=True, channels="sent"):
    """The app with push on (an invented key) or off, and the channels (Pushover) recording
    what they were given and answering ``channels``. The alert itself is the real one call."""
    _, db, state = env
    for name in APNS:
        monkeypatch.delenv(name, raising=False)
    if apns:
        pem = (
            ec.generate_private_key(ec.SECP256R1())
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode()
        )
        monkeypatch.setenv("APNS_KEY_ID", "KEY1234567")
        monkeypatch.setenv("APNS_TEAM_ID", "TEAM123456")
        monkeypatch.setenv("APNS_TOPIC", "com.example.okimono")
        monkeypatch.setenv("APNS_PRIVATE_KEY", pem)
    push.reset()
    s = config.load()  # again, so the APNS settings are read
    alerts = []
    monkeypatch.setattr(notify, "_apprise", lambda *a: alerts.append(a) or channels)
    monkeypatch.setattr(sweep.notify, "send", SEND)
    return s, db, state, alerts, TestClient(create_app(s, db))


def apple_answers(monkeypatch, status=200):
    apple = Apple(status)
    real = push.send
    monkeypatch.setattr(push, "send", functools.partial(real, transport=httpx.MockTransport(apple)))
    return apple


def devices(db):
    with db.tx() as c:
        c.executescript(push.SCHEMA)
    return [dict(x) for x in db.all("SELECT token, environment FROM fk_devices")]


def history(client):
    return client.get("/api/v1/notifications").json()["items"]


def alert_rows(client):
    """The history without the mails kept in it."""
    return [n for n in history(client) if not n["title"].startswith("Okimono:")]


def a_pick(s, db, state):
    """A baseline, then one new listing the model likes: one mail and one alert."""
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3"]
    return sweep.run(db, s)


def test_the_requirements_install_the_push_extra():
    assert "fieldkit[web,push] @" in (ROOT / "requirements.in").read_text()
    pins = (ROOT / "requirements.txt").read_text()
    assert "\nh2==" in pins and "\ncryptography==" in pins


def test_a_phone_registers_and_forgets_its_device(env, monkeypatch):
    _, db, _, _, client = setup(env, monkeypatch)
    r = client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "sandbox"})
    assert r.status_code == 204
    assert devices(db) == [{"token": TOKEN, "environment": "sandbox"}]
    assert client.delete(f"/api/v1/devices/{TOKEN}").status_code == 204
    assert not devices(db)


def test_a_bad_device_token_or_environment_is_refused_as_json(env, monkeypatch):
    _, db, _, _, client = setup(env, monkeypatch)
    r = client.put("/api/v1/devices/nothex", json={"environment": "production"})
    assert r.status_code == 400 and "hexadecimal" in r.json()["error"]
    r = client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "elsewhere"})
    assert r.status_code == 400 and set(r.json()) == {"error"}
    assert not devices(db)


def test_another_site_or_host_cannot_register_a_device(env, monkeypatch):
    _, db, _, _, client = setup(env, monkeypatch)
    r = client.put(
        f"/api/v1/devices/{TOKEN}",
        json={"environment": "production"},
        headers={"origin": "https://evil.example", "sec-fetch-site": "cross-site"},
    )
    assert r.status_code == 403
    r = client.put(
        f"/api/v1/devices/{TOKEN}",
        json={"environment": "production"},
        headers={"host": "evil.test"},
    )
    assert r.status_code == 400
    assert not devices(db)


def test_the_alert_goes_to_the_phones_with_the_same_words(env, monkeypatch):
    s, db, state, alerts, client = setup(env, monkeypatch)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    run = a_pick(s, db, state)
    assert len(alerts) == 1 and len(apple.requests) == 1
    sent, request = alerts[0], apple.requests[0]
    body = json.loads(request.content)
    assert (body["aps"]["alert"]["title"], body["aps"]["alert"]["body"]) == sent[1:3]
    assert body["open"] == f"listings/{sent[3].rsplit('/', 1)[1]}"
    assert request.headers.get("apns-collapse-id") == body["open"].replace("listings/", "listing-")
    assert request.url.path == f"/3/device/{TOKEN}"
    # The open path is the phone API's listing route.
    assert client.get(f"/api/v1/{body['open']}").status_code == 200
    assert db.one("SELECT status, alerts FROM runs WHERE id = ?", run)["alerts"] == "sent"
    # One alert, one line in the history, with where it opens.
    assert [(n["title"], n["open"], n["state_label"]) for n in alert_rows(client)] == [
        (sent[1], body["open"], "Sent")
    ]


def test_a_crashed_sweep_says_so_at_once_unless_told_not_to(env, monkeypatch):
    s, db, _, alerts, client = setup(env, monkeypatch)

    def boom(*_a, **_k):
        raise RuntimeError("a shop's own words")

    monkeypatch.setattr(sweep.twins, "backfill", boom)
    sweep.run(db, s, notify_on=False)
    assert not alerts
    run = sweep.run(db, s)
    assert db.one("SELECT status, error FROM runs WHERE id = ?", run)["error"] == "RuntimeError"
    # the error's name, never its message; the link is the Runs page
    assert [a[1:4] for a in alerts] == [
        ("Problem: the sweep crashed", "RuntimeError", "https://okimono.example.test/runs")
    ]
    assert [n["title"] for n in alert_rows(client)] == ["Problem: the sweep crashed"]
    # and the cluster can see it: the shared metrics carry the failed run
    body = client.get("/metrics").text
    assert 'fieldkit_run_last_status{status="failed"} 1' in body
    assert "fieldkit_run_last_failure_timestamp_seconds " in body


def test_a_sweep_that_read_no_shop_says_so_once_until_one_works(env, monkeypatch):
    s, db, state, alerts, client = setup(env, monkeypatch)
    shop = state["shop"]
    failed = "Problem: the sweep failed"

    def swept(read, **how):
        state["shop"] = shop if read else None
        run = sweep.run(db, s, **how)
        status = db.one("SELECT status FROM runs WHERE id = ?", run)["status"]
        return status, [a[1] for a in alerts]

    assert swept(True) == ("success", [])
    assert swept(False, notify_on=False) == ("failed", [])  # told to be quiet
    assert swept(False) == ("failed", [failed])
    assert alerts[0][2].startswith("Reason: its one source failed. ")
    assert alerts[0][3] == "https://okimono.example.test/runs"
    assert swept(False) == ("failed", [failed])  # already told
    assert swept(True, notify_on=False) == ("success", [failed])  # a quiet one counts as working
    assert swept(False) == ("failed", [failed, failed])
    assert [n["title"] for n in alert_rows(client)] == [failed, failed]


def test_a_mail_that_could_not_be_sent_says_so_once_and_goes_next_time(env, monkeypatch):
    s, db, state, alerts, _ = setup(env, monkeypatch)
    failed = "Problem: the mail failed"
    state["mail"] = "failed: SMTPConnectError"
    run = a_pick(s, db, state)
    row = db.one("SELECT status, listings, alerts FROM runs WHERE id = ?", run)
    assert tuple(row) == ("success", 3, "failed: SMTPConnectError")  # the read did work
    assert [a[1] for a in alerts] == [failed] and "SMTPConnectError" in alerts[0][2]
    sweep.run(db, s)
    assert len(alerts) == 1  # already told
    state["mail"] = "sent"
    sweep.run(db, s)
    assert test_app.subjects(state) == ["Okimono: 1 for you, 0 other new"]
    assert [a[1] for a in alerts] == [failed, "New for you: Item 3"]
    # the weekly mail, on a Monday with nothing new
    state["today"], state["mail"] = dt.datetime(2026, 1, 12, 7, tzinfo=dt.UTC), "failed: OSError"
    sweep.run(db, s)
    assert [a[1] for a in alerts][2:] == [failed]


def test_a_crash_is_told_even_when_the_run_cannot_be_recorded(env, monkeypatch):
    s, db, _, alerts, _ = setup(env, monkeypatch)

    def full(*_a, **_k):
        raise OSError("no space left")

    monkeypatch.setattr(sweep.runs, "finish", full)
    with pytest.raises(OSError):
        sweep.run(db, s)
    assert [a[1] for a in alerts] == ["Problem: the sweep crashed"]


def test_a_sweep_outside_the_web_process_keeps_its_alert_once(env, monkeypatch):
    s, db, state, alerts, client = setup(env, monkeypatch)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    notify.history_in(None)  # as in `python -m okimono sweep`: no phone routes in the process
    a_pick(s, db, state)
    assert len(alerts) == 1 and len(apple.requests) == 1 and len(alert_rows(client)) == 1


def test_the_answer_is_the_channels_alone(env, monkeypatch, caplog):
    s, db, state, alerts, client = setup(env, monkeypatch, channels="failed: refused")
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    with caplog.at_level("INFO", logger="okimono"):
        a_pick(s, db, state)
    assert len(alerts) == 1 and len(apple.requests) == 1
    assert "alert: failed: refused" in caplog.text
    # The phone took it, so the history says it went; it is still one line.
    assert [n["state_label"] for n in alert_rows(client)] == ["Sent"]


def test_with_apns_unset_nothing_reaches_apple_and_pushover_is_unchanged(env, monkeypatch):
    s, db, state, alerts, client = setup(env, monkeypatch, apns=False, channels="off")
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    a_pick(s, db, state)
    assert not apple.requests
    lid = db.one("SELECT id FROM listings WHERE key = '3'")["id"]
    assert alerts == [
        (
            "",
            "New for you: Item 3",
            "£10.00 · Shop",
            f"https://okimono.example.test/listing/{lid}",
            "Open listing",
            notify.NORMAL,
        )
    ]
    assert not alert_rows(client)  # no channel and no phone: never a notification


@pytest.mark.parametrize("how", ["raises", "refused", "unreachable"])
def test_a_failed_push_never_fails_the_sweep_or_the_mail(env, monkeypatch, caplog, how):
    caplog.set_level("INFO", logger="okimono")
    s, db, state, alerts, client = setup(env, monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    if how == "raises":

        def boom(*_a, **_k):
            raise RuntimeError("apple down")

        monkeypatch.setattr(push, "send", boom)
    elif how == "refused":
        apple_answers(monkeypatch, status=403)
    else:

        def unreachable(request):
            raise httpx.ConnectError("no route", request=request)

        monkeypatch.setattr(
            push, "send", functools.partial(push.send, transport=httpx.MockTransport(unreachable))
        )
    run = a_pick(s, db, state)
    assert len(alerts) == 1 and len(state["sent"]) == 1
    row = db.one("SELECT status, alerts FROM runs WHERE id = ?", run)
    assert row["status"] == "success" and row["alerts"] == "sent"
    assert "alert: sent" in caplog.text and len(alert_rows(client)) == 1
    assert db.one("SELECT mailed FROM listings WHERE key = '3'")["mailed"]


def test_push_test_with_no_devices(env, monkeypatch, capsys):
    setup(env, monkeypatch)
    assert cli.main(["push-test"]) == 0
    assert capsys.readouterr().out.strip() == "No devices registered."


def test_push_test_when_every_device_has_expired(env, monkeypatch, capsys):
    monkeypatch.setenv("APNS_KEEP_DAYS", "90")
    _, db, _, _, _ = setup(env, monkeypatch)
    push.register(db, TOKEN, "production", now=0)
    apple = apple_answers(monkeypatch)
    assert cli.main(["push-test"]) == 0
    assert capsys.readouterr().out.strip() == "No devices registered."
    assert not apple.requests and not push.phones(db)


def test_an_unsent_test_with_a_current_device_fails(env, monkeypatch):
    _, db, _, _, _ = setup(env, monkeypatch)
    push.register(db, TOKEN, "production")
    monkeypatch.setattr(push, "test", lambda *_: [])
    assert cli.main(["push-test"]) == 1


@pytest.mark.parametrize("status,code", [(200, 0), (403, 1)])
def test_push_test_reports_each_device(env, monkeypatch, capsys, status, code):
    _, db, _, _, _ = setup(env, monkeypatch)
    push.register(db, TOKEN, "production")
    apple = apple_answers(monkeypatch, status)
    assert cli.main(["push-test"]) == code
    out = capsys.readouterr().out
    assert out.startswith(TOKEN[:8]) and TOKEN not in out
    body = json.loads(apple.requests[0].content)
    assert body["aps"]["alert"] == {"title": "Test alert", "body": "Okimono can reach this phone."}


def test_push_forget_requires_one_match(env, capsys):
    _, db, _ = env
    for token in ("a" * 64, "a" * 8 + "b" * 56, "c" * 64):
        push.register(db, token, "production")
    for device in ("", "dddddddd", "aaaaaaaa"):
        assert cli.main(["push-forget", device]) == 1
        assert capsys.readouterr().out.startswith("failed:")
        assert len(push.phones(db)) == 3
    assert cli.main(["push-forget", "cccccccc"]) == 0
    assert capsys.readouterr().out.strip() == "removed"
    assert [p["device"] for p in push.phones(db)] == ["aaaaaaaa", "aaaaaaaa"]


def enrol(client, token, *claimed):
    """The answer to a registration with the account header once per ``claimed``. The address and
    the body name somebody else each time: neither may decide whose phone it is."""
    headers = [(b"x-signed-in-account", c.encode()) for c in claimed]
    return client.put(
        f"/api/v1/devices/{token}",
        json={"environment": "production", "account": "body"},
        headers=[*headers, (b"x-signed-in-email", b"email@example.com")],
    ).status_code


def owners(db):
    """Each phone's account, by the first character of its token."""
    push.phones(db)  # makes the table a refused registration does not
    return {r["token"][0]: r["account"] for r in db.all("SELECT token, account FROM fk_devices")}


@pytest.mark.parametrize("flag", [None, "false"])
def test_accounts_are_ignored_unless_required(env, monkeypatch, flag):
    if flag:
        monkeypatch.setenv("APNS_REQUIRE_ACCOUNT", flag)
    _, db, _, _, client = setup(env, monkeypatch)
    assert enrol(client, "a" * 64) == enrol(client, "b" * 64, "kim") == 204
    assert enrol(client, "c" * 64, "kim", "sam") == 204
    assert owners(db) == {"a": None, "b": None, "c": None}
    push.register(db, "a" * 64, "production", account="original")
    assert enrol(client, "a" * 64, "other") == 204
    assert owners(db)["a"] == "original"


@pytest.mark.parametrize(
    "claimed",
    [(), ("",), (" ",), ("kim sam",), ("kim\t",), ("kim,sam",), ("kim", "sam"), ("kim", "kim")]
    + [("kím",), ("kim\x7f",), ("k" * 256,)],
)
def test_a_required_account_must_be_one_exact_value(env, monkeypatch, claimed):
    monkeypatch.setenv("APNS_REQUIRE_ACCOUNT", "true")
    _, db, _, _, client = setup(env, monkeypatch)
    assert enrol(client, TOKEN, *claimed) == 403
    assert owners(db) == {}


def test_push_forget_account_removes_only_that_accounts_phones(env, monkeypatch, capsys):
    monkeypatch.setenv("APNS_REQUIRE_ACCOUNT", "true")
    _, db, _, _, client = setup(env, monkeypatch)
    push.register(db, "a" * 64, "production")  # from before accounts were required
    for token, account in (("b", "Kim"), ("c", "Kim"), ("d", "kim"), ("b", "-kim")):
        assert enrol(client, token * 64, account) == 204
    assert owners(db) == {"a": None, "b": "-kim", "c": "Kim", "d": "kim"}

    def forget(account):
        assert cli.main(["push-forget-account", "--", account]) == 0
        return capsys.readouterr().out.strip()

    assert forget("Kim") == "removed 1"
    assert forget("Kim") == "removed 0"
    assert owners(db) == {"a": None, "b": "-kim", "d": "kim"}
    assert forget("-kim") == "removed 1"
    assert enrol(client, "a" * 64, "kim") == 204  # opened again, so it has an account now
    assert forget("kim") == "removed 2"
    subject = "id|" + "x" * 252
    assert enrol(client, TOKEN, subject) == 204
    assert enrol(client, TOKEN, "wrong", "other") == 403
    assert forget(subject) == "removed 1"
    assert owners(db) == {}


@pytest.mark.parametrize(
    "given",
    [[], ["--"], ["--", ""], ["--", " "], ["--", "kim,sam"], ["--", "kim sam"]]
    + [["--", "kim", "sam"], ["-kim"], ["-hkim"], ["--kim=sam"], ["kim", "--sam"]],
)
def test_push_forget_account_never_repeats_what_it_refused(env, monkeypatch, capsys, given):
    _, db, _, _, _ = setup(env, monkeypatch)
    push.register(db, TOKEN, "production", account="kim")
    assert cli.main(["push-forget-account", *given]) == 1
    said = capsys.readouterr()
    assert said.out.startswith("failed:") and "kim" not in said.out + said.err
    assert owners(db) == {"a": "kim"}


def test_the_listing_alert_fixture_is_what_the_alert_sends(env, monkeypatch):
    s, db, state, _, client = setup(env, monkeypatch)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    a_pick(s, db, state)
    got = json.loads(apple.requests[0].content)
    want = json.loads(FIXTURE.read_text())
    lid = db.one("SELECT id FROM listings WHERE key = '3'")["id"]
    assert want["open"] == "listings/3" and lid == 3  # the fixture's id is this test's
    assert got == want


def test_a_mail_is_kept_in_the_history_and_shown_on_the_notifications_page(env, monkeypatch):
    s, db, state, _, client = setup(env, monkeypatch, apns=False)
    a_pick(s, db, state)
    titles = [n["title"] for n in history(client)]
    assert any(t.startswith("Okimono: 1 for you") for t in titles)  # the mail
    assert any(t.startswith("New for you") for t in titles)  # its alert
    page = client.get("/notifications").text
    assert "Okimono: 1 for you" in page and 'href="/notifications"' in page  # and the tab
