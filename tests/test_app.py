"""The behaviours every collector keeps, and this app's own: with the shops, the model and the
mail stubbed. Every name and number here is made up."""

# pylint: disable=too-many-lines  # one file of behaviour tests, kept together

import datetime as dt
import io
import json
import re
import time
from html import unescape

import pytest
from fastapi.testclient import TestClient
from fieldkit import collect, photos, runs
from fieldkit.llm import LLM, Completion
from okimono import collection, config, judge, profile, sources, sweep, twins
from okimono.db import open_db
from okimono.web import create_app

PROFILE = {
    "franchises": {"Monsters": 3},
    "studios": {"Good Studio": 2},
    "aliases": {"Monsters": ["monsters", "pocket monsters"]},
    "characters": {"Monsters": ["Turtle", "Dragon"]},
    "never": ["Villain"],
    "notes": ["Turtle is a favourite."],
}


def item(key, name=None):
    return collect.Item(key, name or f"Item {key}", f"https://shop.example/{key}", "£10.00")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OKIMONO_DATA", str(tmp_path))
    monkeypatch.setenv("OKIMONO_PUBLIC_URL", "https://okimono.example.test")
    # The public URL turns the host check on; the test client calls itself "testserver".
    monkeypatch.setenv("OKIMONO_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("OKIMONO_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("OKIMONO_MAIL_FROM", "noreply@example.test")
    monkeypatch.setenv("OKIMONO_MAIL_TO", "me@example.test")
    s = config.load()
    # "model": a verdict per listing name, or None for no answer
    state = {"shop": ["1", "2"], "mail": "sent", "sent": [], "model": {}, "asked": []}

    def jobs():
        def read():
            if state["shop"] is None:
                raise TimeoutError("shop down")
            return [k if isinstance(k, collect.Item) else item(k) for k in state["shop"]]

        return [("Shop", read)]

    def send(*args):
        if state["mail"] == "sent":
            state["sent"].append(args[4])  # the subject
        return state["mail"]

    def listing(_db, _model, _prof, name, *_):
        state["asked"].append(name)
        return state["model"].get(name, (False, 2, "a character he collects"))

    # A Wednesday, so the Monday heartbeat stays out of every test but its own.
    state["today"] = dt.datetime(2026, 1, 7, 7, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(sweep, "today", lambda _tz: state["today"])
    monkeypatch.setattr(sweep.sources, "jobs", jobs)
    monkeypatch.setattr(sweep.mail, "send", send)
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: "off")
    monkeypatch.setattr(sweep.images, "download", lambda *a, **k: "")
    monkeypatch.setattr(sweep.judge, "listing", listing)
    db = open_db(s.common.db_path)
    profile.save(db, PROFILE)
    return s, db, state


def subjects(state):
    return [x.split(" (")[0] for x in state["sent"]]


def test_the_first_sweep_is_a_baseline_and_new_listings_are_mailed_once(env):
    s, db, state = env
    sweep.run(db, s)
    assert state["sent"] == [] and state["asked"] == []
    state["shop"] = ["1", "2", "3", "3"]  # a feed can show one product twice
    sweep.run(db, s)
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    assert db.one("SELECT mailed FROM listings WHERE key = '3'")["mailed"]


def test_the_backlog_judges_a_baseline_and_mails_only_its_picks(env):
    s, db, state = env
    state["model"] = {"Item 2": (False, 0, "not a franchise he collects")}
    sweep.run(db, s)
    assert sweep.backlog(db, s, 80) == "backlog: 2 judged, 0 left, mail sent"
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    assert db.one("SELECT mailed FROM listings WHERE key = '1'")["mailed"]
    assert db.one("SELECT judged, mailed FROM listings WHERE key = '2'")["mailed"] is None
    assert sweep.backlog(db, s, 80) == "backlog: 0 judged, 0 left, mail none"
    sweep.run(db, s)
    assert len(state["sent"]) == 1 and sorted(state["asked"]) == ["Item 1", "Item 2"]


def test_a_backlog_verdict_on_a_listing_changed_meanwhile_is_not_kept(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)

    def renamed(_db, _model, _prof, name, *_):
        db.run("UPDATE listings SET name = name || ' v2' WHERE name = ?", name)
        return (False, 2, "a character he collects")

    monkeypatch.setattr(sweep.judge, "listing", renamed)
    assert sweep.backlog(db, s, 80).startswith("backlog: 0 judged, 2 left, mail none")
    assert state["sent"] == []


def test_nothing_else_sweeps_while_a_sweep_holds_the_lock(env):
    s, db, _ = env
    with runs.only(db):  # the scheduled sweep, or a command run by hand in another process
        assert sweep.run(db, s) is False
        assert sweep.backlog(db, s, 80) == "backlog: failed: a sweep is running"
    assert sweep.run(db, s) > 0


def test_a_backlog_that_judges_nothing_is_a_failure(env):
    s, db, state = env
    state["model"] = {"Item 1": None, "Item 2": None}
    sweep.run(db, s)
    assert sweep.backlog(db, s, 80) == (
        "backlog: 0 judged, 2 left, mail none; failed: nothing was judged"
    )


def test_a_backlog_pick_hidden_by_a_keyword_since_is_not_mailed(env):
    s, db, state = env
    state["shop"] = [item("1", "Dragon statue")]
    sweep.run(db, s)
    state["mail"] = "failed: SMTPConnectError"
    assert sweep.backlog(db, s, 80).endswith("mail failed: SMTPConnectError")
    profile.save(db, PROFILE | {"exclude": ["dragon"]})
    state["mail"] = "sent"
    assert sweep.backlog(db, s, 80) == "backlog: 0 judged, 0 left, mail none"
    assert state["sent"] == [] and db.one("SELECT dropped FROM listings")["dropped"] == 1


def test_a_failed_send_leaves_the_listing_new(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"], state["mail"] = ["1", "2", "3"], "failed: SMTPConnectError"
    run_id = sweep.run(db, s)
    assert db.one("SELECT alerts FROM runs WHERE id = ?", run_id)["alerts"].startswith("failed")
    state["mail"] = "sent"
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]


def test_a_failed_source_is_not_a_success_and_retires_nothing(env):
    s, db, state = env
    sweep.run(db, s)
    before = runs.last_success(db)
    state["shop"] = None
    run_id = sweep.run(db, s)
    assert db.one("SELECT status FROM runs WHERE id = ?", run_id)["status"] == "failed"
    assert runs.coverage(db, run_id) == ["Shop: FAILED (TimeoutError)"]
    assert runs.last_success(db) == before
    assert db.one("SELECT COUNT(*) n FROM listings")["n"] == 2


def test_a_dropped_or_keyword_hidden_listing_is_never_mailed_or_shown(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", item("3", "Lady statue"), item("4", "Hero NSFW ver.")]
    state["model"] = {"Lady statue": (True, 0, "")}
    sweep.run(db, s)
    assert state["sent"] == []  # nothing left to show: a silent day
    assert state["asked"] == ["Lady statue"]  # the keyword hid the other before any model call
    client = TestClient(create_app(s, db))
    page = client.get("/new").text
    assert "Lady statue" not in page and "Hero NSFW" not in page
    hidden = db.one("SELECT id FROM listings WHERE key = '3'")["id"]
    assert client.get(f"/listing/{hidden}").status_code == 404
    sweep.run(db, s)
    assert state["asked"] == ["Lady statue"]  # done with: not asked about again


def test_a_listing_the_model_did_not_answer_for_is_held_and_asked_again(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", item("3", "Turtle"), item("4", "Mystery")]
    state["model"] = {"Mystery": None}
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    client = TestClient(create_app(s, db))
    assert "Mystery" not in client.get("/new").text and "Mystery" not in client.get("/mail").text
    assert "okimono_unjudged_listings 1" in client.get("/metrics").text
    state["model"] = {}
    sweep.run(db, s)
    assert subjects(state)[1:] == ["Okimono: 1 for you, 0 other new"]
    assert state["asked"].count("Turtle") == 1 and state["asked"].count("Mystery") == 2


def test_a_model_that_answers_nothing_is_a_failed_delivery(env):
    s, db, state = env
    sweep.run(db, s)
    ok = runs.last_success(db, runs.DELIVERED + " AND alerts NOT LIKE 'failed%'")
    state["shop"] = ["1", "2", item("3", "Turtle")]
    state["model"] = {"Turtle": None}
    run_id = sweep.run(db, s)
    assert db.one("SELECT alerts FROM runs WHERE id = ?", run_id)["alerts"].startswith("failed")
    assert runs.last_success(db, runs.DELIVERED + " AND alerts NOT LIKE 'failed%'") == ok


def test_listings_over_the_cap_wait_for_the_next_sweep(env, monkeypatch):
    s, db, state = env
    monkeypatch.setenv("OKIMONO_JUDGE_CAP", "1")
    s = config.load()
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3", "4"]
    sweep.run(db, s)
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"] * 2
    assert sorted(state["asked"]) == ["Item 3", "Item 4"]


def test_a_mail_carries_only_so_many_and_the_rest_follow(env, monkeypatch):
    s, db, state = env
    monkeypatch.setattr(sweep, "MAX_PICKS", 2)
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3", "4", "5"]
    sweep.run(db, s)
    sweep.run(db, s)
    sweep.run(db, s)
    assert subjects(state) == [
        "Okimono: 2 for you, 0 other new",
        "Okimono: 1 for you, 0 other new",
    ]
    assert db.one("SELECT COUNT(*) n FROM listings WHERE mailed IS NOT NULL")["n"] == 3


def test_a_quiet_monday_sends_one_heartbeat_a_week(env):
    s, db, state = env
    state["today"] = dt.datetime(2026, 1, 5, 7, 0, tzinfo=dt.UTC)  # a Monday
    sweep.run(db, s)
    sweep.run(db, s)
    state["today"] += dt.timedelta(days=7)
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: nothing new, still running"] * 2


def test_a_monday_when_no_shop_could_be_read_does_not_say_nothing_is_new(env):
    s, db, state = env
    sweep.run(db, s)
    state["today"] = dt.datetime(2026, 1, 5, 7, 0, tzinfo=dt.UTC)  # a Monday
    state["shop"] = None
    sweep.run(db, s)
    assert state["sent"] == []


def test_a_renamed_listing_is_judged_again_before_it_is_shown(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", item("3", "Turtle")]
    sweep.run(db, s)
    client = TestClient(create_app(s, db))
    assert "Turtle" in client.get("/new").text
    # the shop renames it: a keyword hides it without a model call
    state["shop"] = ["1", "2", item("3", "Turtle NSFW ver.")]
    sweep.run(db, s)
    assert "Turtle" not in client.get("/new").text
    # a rename the keywords do not catch is the model's to judge; no answer, not shown
    state["shop"] = ["1", "2", item("4", "Dragon")]
    sweep.run(db, s)
    state["shop"] = ["1", "2", item("4", "Dragon in a new pose")]
    state["model"] = {"Dragon in a new pose": None}
    run_id = sweep.run(db, s)
    assert "Dragon" not in client.get("/new").text
    assert db.one("SELECT alerts FROM runs WHERE id = ?", run_id)["alerts"].startswith("failed")
    assert client.get("/mail").status_code == 404  # the saved mail shows it as it was
    # the shop stops showing it before the model answers: it is still asked about
    state["shop"] = ["1", "2"]
    state["model"] = {"Dragon in a new pose": (True, 0, "")}
    sweep.run(db, s)
    assert "Dragon" not in client.get("/new").text
    assert db.one("SELECT dropped FROM listings WHERE key = '4'")["dropped"] == 1
    assert len(state["sent"]) == 2  # each was mailed once, when new


def test_a_sample_marks_nothing_and_sends_nothing(env):
    s, db, state = env
    sweep.run(db, s, sample=1)
    assert state["sent"] == [] and state["asked"] == ["Item 1"]
    assert db.get(sweep.LAST_MAIL, None)["sent"] is False
    sweep.run(db, s)  # still the baseline
    assert state["sent"] == []
    state["shop"] = ["2"]  # the sampled listing has gone from the shop's page
    sweep.run(db, s)
    assert state["sent"] == []  # and is not announced later as if it were new


def test_the_rules_score_characters_not_franchises():
    p = profile.clean(PROFILE)
    assert profile.score("Monsters Turtle 1/6", [], "", p)[0] > 30
    assert profile.score("Monsters Bird 1/6", [], "", p) == (
        2,
        ["Monsters, not a character on your list"],
    )
    assert profile.score("Monsters Villain", [], "", p)[0] == -1
    assert profile.score("Turtle (sexy ver.)", [], "", p)[0] == -1
    assert profile.score("Unrelated robot", ["Good Studio"], "", p) == (
        7,
        ["Good Studio (2 owned)"],
    )
    assert profile.lines("Turtle, Dragon\n Turtle \n") == ["Turtle", "Dragon"]


def test_a_verdict_is_only_what_the_model_was_asked_for():
    assert judge.verdict({"drop": False, "like": 3, "reason": "x" * 300}) == (
        False,
        3,
        "x" * 120,
    )
    assert judge.verdict({"drop": True, "like": 0}) == (True, 0, "")
    for bad in (
        None,
        {},
        {"drop": "no", "like": 2},
        {"drop": False, "like": 9},
        {"like": True},
    ):
        assert judge.verdict(bad) is None


ASK = judge.listing  # the real one; the fixture swaps it out for the sweeps


class FakeModel:
    model, on = "m", True

    def __init__(self, answers):
        self.answers, self.calls = list(answers), 0

    def ask(self, *_):
        self.calls += 1
        return self.answers.pop(0)


def test_an_answer_that_is_not_a_verdict_is_asked_again(env):
    _, db, _ = env
    model = FakeModel([{"drop": "false", "like": 2}, {"drop": False, "like": 2, "reason": "ok"}])
    assert ASK(db, model, PROFILE, "Turtle", "Shop", [], None) is None
    assert db.one("SELECT COUNT(*) n FROM llm_cache")["n"] == 0
    assert ASK(db, model, PROFILE, "Turtle", "Shop", [], None) == (
        False,
        2,
        "ok",
    )
    assert ASK(db, model, PROFILE, "Turtle", "Shop", [], None) == (
        False,
        2,
        "ok",
    )
    assert model.calls == 2  # the good answer came from the cache the third time


def test_a_photo_the_model_did_not_answer_for_is_not_judged_on_the_title(env):
    _, db, _ = env
    model = FakeModel([None])
    assert ASK(db, model, PROFILE, "Turtle", "Shop", [], b"photo") is None
    assert model.calls == 1


def test_facts_that_are_not_what_was_asked_for_are_asked_again(env):
    _, db, _ = env
    good = dict.fromkeys(judge.FACT_KEYS, "") | {"scale": "1/6"}
    model = FakeModel([{"scale": ["1/6"]}, good])
    assert judge.facts(db, model, "Scale 1/6") is None
    assert judge.facts(db, model, "Scale 1/6") == {"scale": "1/6"}
    assert judge.facts(db, model, "Scale 1/6") == {"scale": "1/6"} and model.calls == 2


def picture(colour):
    from PIL import Image  # pylint: disable=import-outside-toplevel

    buf = io.BytesIO()
    Image.new("RGB", (2000, 1000), colour).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def page(env, monkeypatch):
    """One mailed listing whose own page has two photos; ``reads`` counts the page reads."""
    s, db, state = env
    reads = []

    def detail(*_):
        reads.append(1)
        return {"images": ["https://shop.example/a.png", "https://shop.example/b.png"], "text": ""}

    def fetch(url, *_):
        if url.endswith("b.png") and state.get("b down"):
            raise TimeoutError
        return picture("white" if url.endswith("a.png") else "grey")

    monkeypatch.setattr(sweep.sources, "detail", detail)
    monkeypatch.setattr(sweep.images, "fetch", fetch)
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3"]
    sweep.run(db, s)

    def listing():
        return dict(db.one("SELECT * FROM listings WHERE key = '3'"))

    return s, db, state, reads, listing


def test_a_listing_page_is_read_again_until_it_is_whole(page):
    from PIL import Image  # pylint: disable=import-outside-toplevel

    s, db, state, reads, listing = page
    state["b down"] = True
    model = FakeModel([{"drop": False}, {"drop": False}])
    first = sweep.fill_detail(db, s, model, listing())
    assert first["complete"] is False and len(first["photos"]) == 1
    state["b down"] = False
    again = sweep.fill_detail(db, s, model, listing())
    assert again["complete"] is True and len(again["photos"]) == 2 and len(reads) == 2
    sweep.fill_detail(db, s, model, listing())
    assert len(reads) == 2 and model.calls == 2  # whole: not read or asked about again
    shown = TestClient(create_app(s, db)).get(f"/listing/{listing()['id']}").text
    for number in (1, 2):
        assert (
            f'popovertarget="fk-zoom-{number}" aria-label="Enlarge Item 3 photo {number} of 2"'
            in shown
        )
    with Image.open(s.img_dir / again["photos"][0]) as big:
        assert max(big.size) == 1600  # the page's copy, not the mail's small one


@pytest.mark.parametrize("clear", [True, False])
def test_restoration_outlasts_an_inflight_gallery_read(page, monkeypatch, clear):
    s, db, _, reads, listing = page
    before = listing()
    model = FakeModel([{"drop": True}])
    sweep.fill_detail(db, s, model, before)
    assert sweep.restore(db, before["id"])
    monkeypatch.setattr(judge, "gallery", lambda *_: clear)
    assert sweep.fill_detail(db, s, model, before) == {"restored": True, "complete": True}
    assert not listing()["dropped"]
    assert sweep.fill_detail(db, s, model, listing()) == {"restored": True, "complete": True}
    assert len(reads) == 2


def test_a_stored_listing_that_is_elsewhere_stays_as_it_was(env, monkeypatch):
    s, db, _ = env
    sweep.run(db, s)
    opened = []
    monkeypatch.setattr(sources.subprocess, "run", lambda cmd, **_: opened.append(cmd))
    db.run("UPDATE listings SET source = 'Tsume', url = 'https://other.test/a' WHERE key = '1'")
    before = dict(db.one("SELECT * FROM listings WHERE key = '1'"))
    model = FakeModel([])
    sweep.fill_detail(db, s, model, before)
    assert not opened and not model.calls
    assert dict(db.one("SELECT * FROM listings WHERE key = '1'")) == before


def test_late_gallery_cannot_replace_the_new_verdict_detail(page):
    s, db, _, _, listing = page
    before = listing()
    db.run("UPDATE listings SET judged_as = 'different' WHERE id = ?", before["id"])
    assert sweep.fill_detail(db, s, FakeModel([{"drop": False}]), before) == {}
    assert not listing()["detail"]


def test_a_page_photo_is_shown_only_once_the_model_has_cleared_it(page):
    s, db, _, _, listing = page
    held = sweep.fill_detail(db, s, FakeModel([None]), listing())
    assert held["photos"] == [] and held["complete"] is False
    client = TestClient(create_app(s, db))
    assert client.get(f"/listing/{listing()['id']}").status_code == 200  # no model: none shown
    assert listing()["dropped"] == 0
    mail = {"subject": "x", "html": "Item 3", "ids": [listing()["id"]], "at": "", "sent": True}
    db.put(sweep.LAST_MAIL, mail)
    assert client.get("/mail").status_code == 200
    assert sweep.fill_detail(db, s, FakeModel([{"drop": True}]), listing()) == {"dropped": True}
    assert listing()["dropped"] == 1
    assert client.get("/mail").status_code == 404  # the saved mail may have shown it
    assert client.get("/").status_code == 200
    db.run("DELETE FROM seen WHERE key = '3'")  # as if its mail had failed and it were owed
    sweep.run(db, s)
    assert listing()["dropped"] == 1  # the page's verdict stands
    assert client.get(f"/listing/{listing()['id']}").status_code == 404
    assert "Item 3" not in client.get("/new").text


def test_a_listing_whose_photo_could_not_be_fetched_is_held(env):
    s, db, state = env
    sweep.run(db, s)
    wanted = collect.Item(
        "3", "Turtle", "https://shop.example/3", image="https://shop.example/3.jpg"
    )
    state["shop"] = ["1", "2", wanted]
    sweep.run(db, s)
    assert state["sent"] == [] and state["asked"] == []  # not judged on its title


def test_a_verdict_on_words_alone_ends_when_a_photo_comes():
    bare = collect.Item("3", "Turtle", "https://shop.example/3")
    shown = collect.Item(
        "3", "Turtle", "https://shop.example/3", image="https://shop.example/3.jpg"
    )
    assert sweep.sig(bare) != sweep.sig(shown)


def test_a_photo_that_will_not_download_uses_none_of_the_cap(env, monkeypatch):
    s, db, state = env
    monkeypatch.setenv("OKIMONO_JUDGE_CAP", "1")
    s = config.load()
    sweep.run(db, s)
    stuck = collect.Item(
        "3", "Turtle", "https://shop.example/3", image="https://shop.example/3.jpg"
    )
    state["shop"] = ["1", "2", stuck, "4"]
    sweep.run(db, s)
    assert state["asked"] == ["Item 4"]  # the one behind it is still judged


def test_a_price_that_is_not_a_number_is_no_price():
    num = collection._num  # pylint: disable=protected-access
    assert num("Infinity") is None and num(1e999) is None and num("12.5") == 12.5


def test_a_listing_owed_a_mail_is_kept_after_the_shop_stops_showing_it(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"], state["mail"] = ["1", "2", "3"], "failed: relay down"
    sweep.run(db, s)
    state["shop"], state["mail"] = ["1", "2"], "sent"  # pushed off the page read
    sweep.run(db, s)
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]


def test_a_shop_description_is_kept_as_text_only():
    got = sources.woo_detail(
        {
            "images": [
                {"src": "https://shop.example/a.jpg"},
                {"src": "javascript:alert(1)"},
            ],
            "description": "<p>Scale: 1/6</p><script>alert(1)</script><ul><li>Height 40cm</li></ul>",
        }
    )
    assert got == {
        "images": ["https://shop.example/a.jpg"],
        "text": "Scale: 1/6\nHeight 40cm",
    }
    shop = sources.Shop("S", "page", "https://s.example", img_match=r"/products/")
    page = {
        "images": ["https://s.example/products/1.jpg", "https://s.example/logo.png"],
        "og": 5,
    }
    assert sources.page_detail(page, shop)["images"] == ["https://s.example/products/1.jpg"]
    coded = sources.Shop("S", "page", "https://s.example", detail_match=r"/images/{slug}/")
    page = {
        "images": [
            "https://s.example/images/AB-1/a.jpg",
            "https://s.example/images/CD-2/b.jpg",
        ]
    }
    got = sources.page_detail(page, coded, "https://s.example/x/AB-1.html?q=1")
    assert got["images"] == ["https://s.example/images/AB-1/a.jpg"]
    # a product page that also shows other products: only this product's photos are kept
    own = sources.Shop("S", "page", "https://s.example", img_match="/p/", own=r"/p/(\d+)/")
    page = {"images": ["https://s.example/p/7/a.jpg", "https://s.example/p/8/b.jpg"]}
    page["og"] = "https://s.example/p/9/other.jpg"
    got = sources.page_detail(page, own, image="https://s.example/p/7/small.jpg")
    assert got["images"] == ["https://s.example/p/7/a.jpg"]
    assert not sources.page_detail(page, own)["images"]


RECORDS = [
    {"id": "T1", "item": "Turtle statue", "maker": "Good Studio", "vendor": "Shop A"}
    | {
        "date": "2024-01-02",
        "gbp_paid": 100.5,
        "franchise": "Monsters",
        "state": "received",
    },
    {"id": "T2", "item": "Dragon statue", "vendor": "Shop B", "gbp_paid": None}
    | {
        "state": "chase: balance/ETA",
        "notes": ["asked in May"],
        "franchise": "Monsters",
    },
    {
        "id": "T3",
        "item": "Robot",
        "vendor": "Shop A",
        "gbp_paid": 20,
        "state": "refunded",
    },
    {"id": "T4", "item": "Folded away", "state": "merged"},
]


def test_the_collection_loads_as_a_whole_and_pages_show_it(env):
    s, db, _ = env
    assert collection.replace(db, RECORDS) == 3
    assert collection.owned_counts(db) == {"Monsters": 2}
    with pytest.raises(ValueError):
        collection.replace(db, [{"id": "X"}])
    assert len(collection.find(db)) == 3  # a refused load changes nothing
    client = TestClient(create_app(s, db))
    home = client.get("/collection").text
    assert "Turtle statue" in home and "£120.50" in home and "1 with no price" in home
    assert "Dragon statue" in client.get("/orders").text
    assert "Turtle statue" not in client.get("/orders").text
    assert "Robot" not in client.get("/collection?show=have").text
    assert "asked in May" in client.get("/item/T2").text
    assert client.get("/item/T4").status_code == 404
    up = client.post(
        "/import",
        data={"kind": "collection"},
        files={"file": ("c.json", json.dumps(RECORDS[:1]), "application/json")},
        follow_redirects=False,
    )
    assert up.status_code == 303 and len(collection.find(db)) == 1
    bad = client.post("/import", data={"kind": "collection"}, files={"file": ("c.json", "{")})
    assert bad.status_code == 400 and len(collection.find(db)) == 1


def test_a_piece_shows_its_photo_and_keeps_it_when_the_records_are_reloaded(env, monkeypatch):
    s, db, _ = env
    client = TestClient(create_app(s, db, start_scheduler=False))
    records = [{"id": "S001", "item": "Turtle statue", "state": "received"}]
    collection.replace(db, records)
    assert "No photo yet" in client.get("/collection").text
    sent = client.post(
        "/item/S001/photo", files={"file": ("a.png", picture("red"))}, follow_redirects=False
    )
    assert sent.status_code == 303
    assert client.post("/item/S001/photo", files={"file": ("a.txt", b"no")}).status_code == 400
    assert client.post("/item/S999/photo", files={"file": ("a.png", b"x")}).status_code == 404
    collection.replace(db, records)
    name = collection.find(db)[0]["photo"]
    assert name and f"/img/{name}" in client.get("/collection").text
    got = client.get(f"/img/{name}")
    assert got.status_code == 200
    assert got.headers["cache-control"] == "private, max-age=31536000, immutable"
    again = client.get(f"/img/{name}", headers={"If-None-Match": got.headers["etag"]})
    assert again.status_code == 304 and not again.content
    # A link brings a piece without an upload its photo; a link that is not https is refused.
    db.run("DELETE FROM piece_photos")
    monkeypatch.setattr("okimono.web.images.download", lambda *a, **k: "fetched.jpg")
    links = json.dumps({"S001": "https://shop.example/a.jpg"})
    client.post("/import", data={"kind": "photos"}, files={"file": ("p.json", links)})
    for _ in range(50):
        if collection.find(db)[0]["photo"] == "fetched.jpg":
            break
        time.sleep(0.05)
    assert collection.find(db)[0]["photo"] == "fetched.jpg"
    # A link whose photo cannot be fetched leaves the one already there.
    monkeypatch.setattr("okimono.web.images.download", lambda *a, **k: "")
    links = json.dumps({"S001": "https://shop.example/gone.jpg"})
    client.post("/import", data={"kind": "photos"}, files={"file": ("p.json", links)})
    time.sleep(0.3)
    assert collection.find(db)[0]["photo"] == "fetched.jpg"
    bad = client.post(
        "/import", data={"kind": "photos"}, files={"file": ("p.json", '{"S001": "file:///x"}')}
    )
    assert bad.status_code == 400


def test_likes_are_edited_in_the_app(env):
    s, db, _ = env
    client = TestClient(create_app(s, db))
    assert "Turtle, Dragon" in client.get("/profile").text
    seen = profile.current(db)
    assert f'name="seen" value="{seen}"' in client.get("/profile").text
    form = {
        "seen": seen,
        "chars:Monsters": "Turtle\nBird",
        "never": "Villain, Rival",
        "notes": "One.\nTwo.",
    }
    form |= {"add_franchise": "Robots", "add_characters": "Unit One"}
    saved = client.post("/profile", data=form, follow_redirects=False)
    assert saved.headers["location"] == "/profile?saved=1"
    # The same form again was made from likes that have since changed: nothing is saved.
    again = client.post("/profile", data=form | {"never": "Nobody"}, follow_redirects=False)
    assert again.headers["location"] == "/profile?stale=1"
    assert profile.load(db)["never"] == ["Villain", "Rival"]
    assert "Not saved" in client.get("/profile?stale=1").text
    p = profile.load(db)
    assert p["characters"] == {"Monsters": ["Turtle", "Bird"], "Robots": ["Unit One"]}
    assert p["never"] == ["Villain", "Rival"] and p["notes"] == ["One.", "Two."]
    assert p["studios"] == {"Good Studio": 2}  # parts the form does not carry are kept


def test_pages_health_and_metrics(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3"]
    sweep.run(db, s)
    client = TestClient(create_app(s, db))
    assert "Item 3" in client.get("/new").text and "Item 1" not in client.get("/new").text
    shown = db.one("SELECT id FROM listings WHERE key = '3'")["id"]
    assert "Open at Shop" in client.get(f"/listing/{shown}").text
    assert (
        "Item 3" in client.get("/mail").text and "Shop: ok, 3 listings" in client.get("/runs").text
    )
    assert client.get("/health").json()["ok"] is True
    body = client.get("/metrics").text
    assert "okimono_listings 3" in body and "okimono_last_success_timestamp_seconds 0" not in body
    # the series every app shares, from the ledger and the schedule
    assert "fieldkit_schedule_interval_seconds " in body and "fieldkit_run_last_items" in body
    assert client.get("/img/..%2Fokimono.db").status_code == 404


def test_a_missing_item_page_names_where_to_go_instead(env):
    s, db, _ = env
    client = TestClient(create_app(s, db))
    html = {"accept": "text/html"}
    for path, said, label, href in (
        ("/item/T404", "Piece not found.", "Open the Collection", "/"),
        ("/listing/999999", "Listing not found.", "Open New", "/new"),
        ("/mail", "No email on record.", "Open Runs", "/runs"),
    ):
        got = client.get(path, headers=html)
        assert got.status_code == 404 and said in got.text, path
        assert label in got.text and f'href="{href}"' in got.text, path


def test_a_browser_gets_the_shared_not_found_page_and_the_api_keeps_json(env):
    s, db, _ = env
    client = TestClient(create_app(s, db))
    html = {"accept": "text/html"}
    got = client.get("/no-such-page", headers=html)
    assert got.status_code == 404 and "Page not found" in got.text
    assert 'href="/"' in got.text and "Back to Okimono" in got.text
    api = client.get("/api/v1/no-such-thing", headers=html)
    assert api.status_code == 404 and set(api.json()) == {"error"}
    assert client.get("/no-such-page").headers["content-type"].startswith("application/json")


def test_pages_mail_and_alert_follow_the_shared_design(env, monkeypatch):
    s, db, state = env
    alerts = []
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: alerts.append(a) or "sent")
    sweep.run(db, s)
    state["shop"] = ["1", "2", item("3", "Turtle statue")]
    sweep.run(db, s)
    client = TestClient(create_app(s, db))
    page = client.get("/new").text
    assert (
        'data-app="okimono"' in page and "/design/app.css" in page and "okimono-favicon.svg" in page
    )
    assert "fonts.googleapis.com" not in page
    assert client.get("/design/icons/okimono.svg").status_code == 200
    _, title, body, link, button = alerts[0]
    assert title == "New for you: Turtle statue" and body == "£10.00 · Shop"
    assert link.startswith("https://okimono.example.test/listing/") and button == "Open listing"
    mail = client.get("/mail").text
    assert "1 for you, 0 other new" in mail and "Open listing" in mail and "#b0147a" in mail
    assert "/mail" in mail and "Read this on the web" in mail
    # the mail opens with one button, and the page it goes to holds its listing, to be rated
    assert mail.count("Open in Okimono") == 1 and "/mail/rate" not in mail
    rate = mail.index('href="https://okimono.example.test/rate?k=')
    assert rate < mail.index("Turtle statue")
    path = unescape(mail[rate:].split('"')[1]).removeprefix("https://okimono.example.test")
    rating = client.get(path).text
    assert "Turtle statue" in rating and 'value="good"' in rating and 'value="bad"' in rating
    heartbeat = sweep.render(s, [], [], [], "Okimono: nothing new", "Nothing new")[0]
    assert "Open Okimono" in heartbeat and "/mail" not in heartbeat and "/today" not in heartbeat
    opens = "https://okimono.example.test/open?to="
    assert heartbeat.count(f'href="{opens}%2Fnew&amp;phone=new"') == 2  # the button and the foot
    # with nothing to rate the button goes to New: the web page, offering the app on mobile
    # regardless of which phone last called the API.
    to = unescape(heartbeat.split('href="https://okimono.example.test/open?')[1].split('"')[0])
    app = "/new?fk_open=new"
    for called, agent, lands in (
        ("", "iPhone", app),
        ("0.4.10", "iPhone", app),
        ("0.4.11", "iPhone", app),
        ("0.4.11", "Macintosh", "/new"),
    ):
        if called:
            phone = {"user-agent": f"Okimono/{called} (4; iOS 27.2)"}
            assert client.get("/api/v1/status", headers=phone).status_code == 200
        got = client.get(f"/open?{to}", headers={"user-agent": agent}, follow_redirects=False)
        assert got.headers["location"] == lands


KAIO = "Legend Of Zelda Singularity Studio Link Resin Statue"
FNC = "\u3010PRE-ORDER\u3011Singularity Studio Link"


def test_the_noise_in_a_name_is_not_what_it_is_called():
    assert twins.tokens(KAIO) == {"legend", "zelda", "singularity", "link"}
    assert twins.tokens(FNC) == {"singularity", "link"}
    assert twins.tokens("[In Stock] Prime One 1/4 Hero Statue (Deluxe Ver.) 45cm") == {
        "prime",
        "one",
        "hero",
    }


def test_the_candidate_rule_matches_the_same_statue_and_not_a_lookalike():
    assert twins.alike(KAIO, FNC) == 2  # the real pair: one shop adds the franchise
    # the real pair: one shop writes the accent
    assert twins.alike(
        "Odin Studio \u2013 Bulbasaur Pok\u00e9mon", "Pokemon Odin Studio Bulbasaur Statue"
    )
    assert twins.tokens("\u30ac\u30f3\u30c0\u30e0") == {
        "\u30ac\u30f3\u30c0\u30e0"
    }  # kana marks stay
    # the same studio's other character; the same character by another studio
    assert not twins.alike(FNC, "Singularity Studio Zelda Statue")
    assert not twins.alike(FNC, "Prime One Studio Link Statue")
    # a bare character name is never enough, whatever it sits in
    assert not twins.alike("Link", "Link & Zelda Duo Statue")
    assert not twins.alike("Link Statue", "Singularity Studio Link")
    # with the maker named, "Link" against "Link & Zelda" is a candidate: names cannot tell a
    # larger piece from the same one, so the model is asked and says no
    assert twins.alike("Singularity Studio Link", "Singularity Studio Link & Zelda")
    others = [
        (1, "Singularity Studio Zelda"),
        (2, KAIO),
        (3, "Singularity Link Zelda Duo"),
        (4, FNC),
    ]
    assert twins.candidates(FNC, others, cap=2) == [2, 3]


def test_names_with_one_maker_and_little_else_in_common_are_still_a_question():
    ship = "Harbour Studio \u2013 Gull Ship Commander Ver. Tide and Deepwater"
    fleet = "Tide and Deepwater Harbour Studio Fleet Colonel Gull Resin Statue"
    assert not twins.alike(ship, fleet)  # two shops, one statue, other words for its rank
    assert twins.few(ship, fleet) == twins.few(fleet, ship) == 3
    # no series in one name: the character is enough
    assert twins.few(ship, "\u3010PRE-ORDER\u3011Harbour Studio 1:6 Farspace Colonel Gull") == 1
    assert (
        twins.few("Pokemon \u00c9lan Studio Meltan", "Elan Studios \u2013 Hoopa Pok\u00e9mon") == 1
    )
    # what a shop puts round the studio is not its name
    for put in (
        "1/6 Scale Harbour Studio",
        "Pre-order Harbour Studio",
        "[Harbour Studio]",
        "Tide - Harbour Studio",
        "Studio Tern \u2013 Harbour Studio",
    ):
        assert twins.maker(put)[-1:] == ["harbour"] and len(twins.maker(put)) == 1
        assert twins.few(f"{put} Gull Ship Commander", fleet) >= 1
    assert not twins.few("Back Order Harbour Studio Gull", "Harbour Studio Tern Back Order")
    # another maker, no maker, or only the maker and an "x" in common: no question
    assert not twins.few(ship, "Tide and Deepwater Anchor Studio Fleet Colonel Gull")
    assert not twins.few(ship, "Tide and Deepwater Gull Official Statue")
    assert not twins.few("Harbour Studio \u2013 Gull x Wren", "Harbour Studio Finch x Heron")
    # names that read alike come first, whatever the others share
    close = "Harbour Studio Gull Ship Commander"
    assert twins.candidates(ship, [(1, fleet), (2, close)]) == [2, 1]
    assert twins.candidates(ship, [(1, fleet), (2, close)], cap=1) == [2]


def art(seed, quality=90, scale=1.0, size=(450, 640)):
    """A synthetic product shot: grey background, a few shapes laid out from the seed."""
    import random  # pylint: disable=import-outside-toplevel

    from PIL import Image, ImageDraw  # pylint: disable=import-outside-toplevel

    rng, im = random.Random(seed), Image.new("RGB", size, (235, 235, 235))
    draw = ImageDraw.Draw(im)
    for _ in range(4):
        x, y = rng.randrange(20, 300), rng.randrange(20, 440)
        box = (x, y, x + rng.randrange(60, 150), y + rng.randrange(100, 190))
        shape = draw.ellipse if rng.random() < 0.5 else draw.rectangle
        shape(box, fill=tuple(rng.randrange(0, 120) for _ in range(3)))
    if scale != 1.0:
        im = im.resize((int(size[0] * scale), int(size[1] * scale)))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


@pytest.fixture
def shops(env, monkeypatch):
    """Two shops, each listing a piece with a stored photo; the fake model's answers to the
    same-statue question come from ``state['same']`` (a dict, or None for a failed call)."""
    s, db, state = env
    state.update(same={"same": True}, questions=[], shops={"Kaioland": [], "FNC": []}, art={})

    def jobs():
        return [
            (
                n,
                lambda n=n: [
                    collect.Item(
                        k, nm, f"https://{n}.example/{k}", p, f"https://{n}.example/{k}.png"
                    )
                    for k, nm, p in state["shops"][n]
                ],
            )
            for n in state["shops"]
        ]

    def download(url, *_a, **_k):
        name = url.rsplit("/", 1)[1]
        seed = state["art"].get(name, name)  # two listings can show one picture, re-encoded
        (s.img_dir / name).write_bytes(art(seed, 95 if name.startswith("k") else 55))
        return name

    class Fake(LLM):
        def complete_full(
            self, prompt, photos=None, max_tokens=1500, **_k
        ):  # pylint: disable=unused-argument
            state["questions"].append(prompt)
            if state["same"] is None:
                return None
            self.usage.calls += 1  # the library counts only an answer it got
            return Completion(json.dumps(state["same"]), "stop")

    monkeypatch.setattr(sweep.sources, "jobs", jobs)
    monkeypatch.setattr(sweep.images, "download", download)
    monkeypatch.setattr(sweep, "LLM", lambda *a: Fake("http://model.example", "k", "m"))
    return s, db, state


@pytest.fixture
def pairs(shops):
    """The two shops after their baseline, each then listing one more piece."""
    s, db, state = shops
    state["shops"] |= {"Kaioland": [("1", "Other thing", "£1")], "FNC": [("2", "Another", "£2")]}
    sweep.run(db, s)  # the baseline
    state["shops"]["Kaioland"].append(("k", KAIO, "£420.00"))
    state["shops"]["FNC"].append(("f", FNC, "£389.00"))
    return s, db, state


def mailed(db):
    return sweep.last_mail(db)["html"]


def singularity_titles(html):
    """Count visible linked names, independent of the photo's accessible label."""
    return len(re.findall(r">[^<]*Singularity[^<]*</a>", html))


def test_one_statue_in_two_shops_is_one_card_with_both_prices(pairs):
    s, db, state = pairs
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    html = mailed(db)
    assert "\u00a3420.00" in html and "\u00a3389.00" in html and ">Kaioland</a>" in html
    assert ">FNC</a>" in html and singularity_titles(html) == 1
    assert db.one("SELECT COUNT(*) n FROM listings WHERE mailed IS NOT NULL")["n"] == 2
    client = TestClient(create_app(s, db))
    new = client.get("/new").text
    assert new.count('class="cell"') == 1 and "\u00a3420.00" in new and "\u00a3389.00" in new
    head = db.one("SELECT id FROM listings WHERE key = 'k'")["id"]
    assert "\u00a3389.00" in client.get(f"/listing/{head}").text


@pytest.mark.parametrize("same", [True, False])
def test_the_model_decides_for_one_maker_and_character_in_other_words(pairs, same):
    """Two statues of one character by one maker stay two cards when the model says no, and the
    pair is asked about once."""
    s, db, state = pairs
    state["same"] = {"same": same}
    state["shops"]["Kaioland"][-1] = ("k", "Tide Harbour Studio Fleet Colonel Gull", "\u00a3420.00")
    state["shops"]["FNC"][-1] = ("f", "Harbour Studio \u2013 Gull Ship Commander", "\u00a3389.00")
    sweep.run(db, s)
    sweep.pair_up(db, s, 40)
    assert sum("Ship Commander" in q and "Fleet" in q for q in state["questions"]) == 1
    rows = [dict(r) for r in db.all("SELECT * FROM listings WHERE key IN ('k', 'f')")]
    assert len(twins.cards(db, rows)) == (1 if same else 2)


def test_the_mail_gives_the_other_listings_full_width_photos_that_fit_one_request(env, monkeypatch):
    """Photos over what the mail can carry shrink, the picks' after the rest's; one used twice
    counts once; what cannot fit is left out, and its listing stays."""
    from PIL import Image  # pylint: disable=import-outside-toplevel

    s = env[0]
    rows = []
    for i in range(6):
        (s.img_dir / f"{i}.jpg").write_bytes(art(i))
        rows.append(
            {"id": i, "name": f"Piece {i}", "photo": f"{i}.jpg", "price": "", "source": "Shop"}
        )
    picks, rest = [r | {"reason": "a character you collect"} for r in rows[:1]], rows[1:]

    def fit(limit, others=None):
        monkeypatch.setattr(sweep, "MAX_PHOTO_BYTES", limit)
        made = sweep.fitted(s, picks, rest if others is None else others)
        size = sum(map(len, made.values()))
        assert size <= limit
        return size, [Image.open(io.BytesIO(j)).height for j in made.values()]

    full, tall = fit(10**9)
    assert tall == [640] * 6
    assert fit(full, rest + rest) == (full, tall)
    assert fit(full - 1)[1] == [640] + [560] * 5
    html, _, photos, _ = sweep.render(s, picks, rest, [], "Subject", "Heading")
    assert html.count('width="558"') == 6 and len(photos.parts) == 7  # and the app's icon
    least = sum(len(sweep.mail.thumb(s.img_dir / r["photo"], 320)) for r in rows)
    assert fit(least)[1] == [320] * 6
    assert fit(least - 1)[1] == [320] * 5
    html, _, photos, _ = sweep.render(s, picks, rest, [], "Subject", "Heading")
    assert "Piece 5" in html and len(photos.parts) == 6


def test_a_mail_of_sixty_statues_is_not_cut_off_by_gmail(env):
    """Every statue in two shops. The full web copy keeps its cards and inline photos stay in the mail."""
    s, url = env[0], "https://shop.example/product/" + "a-long-product-name-" * 4
    rows = []
    for i in range(sweep.MAX_PICKS + sweep.MAX_REST):
        (s.img_dir / f"{i}.jpg").write_bytes(art(i, size=(45, 64)))
        one = {"id": 1000 + i, "source": "Shop", "price": "USD $1,234.00", "url": url}
        rows.append(one | {"name": "A Studio Name " * 5, "photo": f"{i}.jpg"})
        rows[i] |= {"reason": "a character you collect " * 3, "shops": [one] * 2}
    picks, rest = rows[: sweep.MAX_PICKS], rows[sweep.MAX_PICKS :]
    html, text, photos, web = sweep.render(s, picks, rest, [], "Subject", "Heading")
    assert len(photos.parts) == 61 and html.count(">Shop</a>") == 120
    assert "Compact view · 60 items" in html and len(html.encode()) <= sweep.mail.CLIPPED
    assert "Compact view" not in web and len(web.encode()) > sweep.mail.CLIPPED
    for i in range(1000, 1060):  # the phone app's page from the mail, the web's from its copy
        assert f"/open?to=%2Flisting%2F{i}&amp;phone=listings%2F{i}" in html
        assert f'/listing/{i}"' in web and f"/listing/{i}" in text


def test_a_pair_the_model_calls_different_stays_two_cards(pairs):
    s, db, state = pairs
    state["same"] = {"same": False}
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 2 for you, 0 other new"]
    assert db.one("SELECT COUNT(*) n FROM listings WHERE twin_of IS NOT NULL")["n"] == 0


@pytest.mark.parametrize("answer", [None, {"same": "yes"}, {"drop": False}])
def test_a_failed_or_malformed_answer_leaves_two_cards(pairs, answer):
    s, db, state = pairs
    state["same"] = answer
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 2 for you, 0 other new"]
    assert db.one("SELECT COUNT(*) n FROM llm_cache WHERE answer LIKE '%same%'")["n"] == 0


def test_a_listing_with_no_photo_is_not_asked_about(pairs, monkeypatch):
    s, db, state = pairs
    monkeypatch.setattr(sweep.images, "download", lambda *a, **k: "")
    state["shops"]["FNC"][-1] = ("f", FNC, "\u00a3389.00")
    db.run("UPDATE listings SET image = ''")
    state["shops"]["Kaioland"][-1] = ("k", KAIO, "\u00a3420.00")
    sweep.run(db, s)
    assert state["questions"] == []


def test_a_pick_at_a_new_shop_for_a_statue_mailed_days_ago_is_mailed_as_a_pick(pairs):
    s, db, state = pairs
    state["shops"]["FNC"].pop()
    sweep.run(db, s)  # day 1: the Kaioland listing alone, mailed as a pick
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    first = db.one("SELECT mailed FROM listings WHERE key = 'k'")["mailed"]
    state["today"] += dt.timedelta(days=3)
    state["shops"]["FNC"].append(("f", FNC, "\u00a3389.00"))
    sweep.run(db, s)  # day 4: FNC lists the same statue, linked as its twin
    k, f = (db.one("SELECT * FROM listings WHERE key = ?", x) for x in ("k", "f"))
    assert f["twin_of"] == k["id"]
    assert subjects(state)[1:] == ["Okimono: 1 for you, 0 other new"]
    html = mailed(db)
    assert ">FNC</a>" in html and "\u00a3389.00" in html and singularity_titles(html) == 1
    assert f["mailed"] and k["mailed"] == first  # B marked; A keeps its first date
    assert db.all(sweep.OWED, -1) == []
    sweep.run(db, s)
    assert len(state["sent"]) == 2  # nothing mailed twice
    page = TestClient(create_app(s, db)).get("/new").text
    assert page.count('class="cell"') == 1 and "\u00a3389.00" in page


def test_two_listings_of_one_statue_new_the_same_day_are_one_card_naming_the_other(pairs):
    s, db, state = pairs
    sweep.run(db, s)  # both new in this sweep, linked, one card in one mail
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    rows = [dict(db.one("SELECT * FROM listings WHERE key = ?", x)) for x in ("k", "f")]
    out = twins.settle(db, rows)
    assert [r["key"] for r in out] == ["k"] and out[0]["also"] == [("FNC", "f")]


def test_a_dropped_member_is_not_shown_through_its_group(pairs):
    s, db, _ = pairs
    sweep.run(db, s)
    db.run("UPDATE listings SET dropped = 1 WHERE key = 'f'")
    client = TestClient(create_app(s, db))
    page = client.get("/new").text
    assert "\u00a3420.00" in page and "\u00a3389.00" not in page
    assert [
        m["key"]
        for m in twins.cards(db, [dict(db.one("SELECT * FROM listings WHERE key = 'k'"))])[0][
            "shops"
        ]
    ] == ["k"]


def test_the_cap_on_questions_is_honoured_and_logged(pairs, monkeypatch, caplog):
    _, db, state = pairs
    state["same"] = {"same": False}
    state["shops"]["FNC"].append(
        ("g", "Singularity Studio Link Zelda Legend Statue", "\u00a3400.00")
    )
    monkeypatch.setenv("OKIMONO_TWIN_CAP", "1")
    sweep.run(db, config.load())
    assert len(state["questions"]) == 1
    assert "same-statue questions this pass (cap reached)" in caplog.text


def test_twins_links_picks_already_stored_and_asks_each_pair_once(pairs):
    s, db, state = pairs
    state["same"] = None  # the model was down during the sweep
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 2 for you, 0 other new"]
    state["same"] = {"same": True}
    assert sweep.pair_up(db, s, 10) == "twins: 1 linked"
    assert db.one("SELECT COUNT(*) n FROM listings WHERE twin_of IS NOT NULL")["n"] == 1
    asked = len(state["questions"])
    for _ in range(3):
        sweep.pair_up(db, s, 10)
    state["same"] = {"same": False}
    assert len(state["questions"]) == asked
    # the other order of the same pair is the same question
    again = sweep.pair_up(db, s, 10)
    assert again == "twins: 0 linked" and len(state["questions"]) == asked


def test_a_photo_hash_survives_a_re_encode_and_tells_other_pictures_apart():
    base = twins.dhash(art("zelda", 95))
    assert len(base) == 16
    # one picture saved at lower quality and a little smaller: the pair the shops show
    reencoded = [
        twins.apart(base, twins.dhash(art("zelda", q, sc)))
        for q, sc in ((60, 1), (40, 0.97), (75, 1.04))
    ]
    # other statues on the same plain background
    others = [twins.apart(base, twins.dhash(art(f"other{n}"))) for n in range(8)]
    assert max(reencoded) <= twins.MAX_BITS < min(others) - 10, (reencoded, others)
    assert twins.dhash(b"not an image") is None


def test_the_same_picture_in_two_shops_is_one_statue_without_asking_the_model(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}  # the studio's own promotional image, re-encoded
    state["same"] = None  # a model that never answers cannot be needed
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    assert state["questions"] == []
    html = mailed(db)
    assert "£420.00" in html and "£389.00" in html and singularity_titles(html) == 1


def test_the_photo_signal_comes_before_the_name_and_needs_no_name_match(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    state["shops"]["FNC"][-1] = ("f", "Completely different words", "£389.00")
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"] and state["questions"] == []


def test_a_picture_shared_by_many_listings_is_a_placeholder_and_groups_nothing(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    for n in range(4):  # more listings than a statue has shops, all showing that picture
        state["art"][f"x{n}.png"] = "k.png"
        state["shops"]["FNC"].append((f"x{n}", f"Unrelated thing {n}", "£5.00"))
    state["same"] = {"same": False}
    sweep.run(db, s)
    assert db.one("SELECT COUNT(*) n FROM listings WHERE twin_of IS NOT NULL")["n"] == 0


def test_hashes_are_filled_in_for_old_rows_by_the_twins_command_and_a_sweep(pairs):
    s, db, _ = pairs
    sweep.run(db, s)
    db.run("UPDATE listings SET photo_hash = NULL")
    assert twins.backfill(db, s, 1) == 1
    assert db.one("SELECT COUNT(*) n FROM listings WHERE photo_hash IS NULL")["n"] > 0
    sweep.pair_up(db, s, 10)
    assert (
        db.one("SELECT COUNT(*) n FROM listings WHERE photo != '' AND photo_hash IS NULL")["n"] == 0
    )


def test_a_placeholder_is_counted_over_every_listing_not_only_the_picks(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    for n in range(3):  # shown nowhere, but the same picture: this is a shop's stock image
        state["art"][f"x{n}.png"] = "k.png"
        state["shops"]["FNC"].append((f"x{n}", f"Unrelated {n}", "\u00a35.00"))
        state["model"][f"Unrelated {n}"] = (False, 0, "not for him")
    state["same"] = {"same": False}
    sweep.run(db, s)
    assert db.one("SELECT COUNT(*) n FROM listings WHERE photo_hash != ''")["n"] >= 5
    assert db.one("SELECT COUNT(*) n FROM listings WHERE twin_of IS NOT NULL")["n"] == 0


def test_a_statue_the_latest_read_no_longer_shows_still_matches_a_new_listing(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    state["shops"]["FNC"].pop()
    sweep.run(db, s)
    assert len(state["sent"]) == 1
    state["shops"]["Kaioland"].pop()  # pushed off the shop's first page, still for sale
    db.run("UPDATE listings SET last_seen = '2020-01-01 00:00:00' WHERE key = 'k'")
    state["shops"]["FNC"].append(("f", FNC, "\u00a3389.00"))
    sweep.run(db, s)
    assert len(state["sent"]) == 2  # the new shop's listing is news; its card lists both
    assert "https://Kaioland.example/k" in mailed(db) and ">FNC</a>" in mailed(db)
    page = TestClient(create_app(s, db)).get("/new").text
    assert "\u00a3420.00" in page and "\u00a3389.00" in page
    assert "https://Kaioland.example/k" in page


def test_a_pick_first_seen_long_ago_is_not_compared(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    state["shops"]["FNC"].pop()
    sweep.run(db, s)
    db.run("UPDATE listings SET first_seen = '2020-01-01 00:00:00' WHERE key = 'k'")
    state["shops"]["FNC"].append(("f", FNC, "\u00a3389.00"))
    sweep.run(db, s)
    assert len(state["sent"]) == 2 and twins.RECENT_DAYS == 180


def test_the_backlog_groups_before_it_mails(shops):
    s, db, state = shops
    state["art"] = {"f.png": "k.png"}
    state["shops"] = {
        "Kaioland": [("k", KAIO, "\u00a3420.00")],
        "FNC": [("f", FNC, "\u00a3389.00")],
    }
    sweep.run(db, s)  # the baseline stores both without a verdict
    assert sweep.backlog(db, s, 80) == "backlog: 2 judged, 0 left, mail sent"
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"] and state["questions"] == []


def test_once_the_cap_is_reached_photo_matches_and_stored_answers_still_apply(shops, monkeypatch):
    s, db, state = shops
    monkeypatch.setenv("OKIMONO_TWIN_CAP", "1")
    state["shops"] = {
        "Kaioland": [("1", "Other thing", "\u00a31")],
        "FNC": [("2", "Another", "\u00a32")],
    }
    sweep.run(db, s)
    state["art"] = {"y.png": "x.png"}  # these two share a picture and nothing in a name
    state["same"] = {"same": False}
    state["shops"]["Kaioland"] += [("k", KAIO, "\u00a31"), ("x", "Alpha Beta", "\u00a32")]
    state["shops"]["FNC"] += [
        ("f", FNC, "\u00a33"),
        ("g", "Singularity Studio Link Zelda Legend", "\u00a34"),
        ("y", "Gamma Delta", "\u00a35"),
    ]
    sweep.run(db, config.load())
    assert len(state["questions"]) == 1  # the cap
    linked = [r["key"] for r in db.all("SELECT key FROM listings WHERE twin_of IS NOT NULL")]
    assert linked == ["y"]  # the identical picture was grouped after the cap was hit
    # an answer already stored is applied when no question is left to ask
    state["same"] = {"same": True}
    sweep.pair_up(db, s, 5)  # asks the other pair once; the first pair's answer is stored
    asked = len(state["questions"])
    db.run("UPDATE listings SET twin_of = NULL")
    assert sweep.pair_up(db, s, 0).startswith("twins: ")
    assert len(state["questions"]) == asked
    assert db.one("SELECT COUNT(*) n FROM listings WHERE twin_of IS NOT NULL")["n"] >= 1


def test_the_twins_command_links_equal_photos_even_when_the_model_is_off(pairs, monkeypatch):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    state["same"] = None
    sweep.run(db, s)
    db.run("UPDATE listings SET twin_of = NULL")
    monkeypatch.setattr(sweep, "LLM", lambda *a: LLM("", "", ""))
    assert sweep.pair_up(db, s, 5) == "twins: 1 linked (the model is off: photos only)"


def test_the_new_page_shows_every_shop_of_a_statue_inside_its_card(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    sweep.run(db, s)
    page = TestClient(create_app(s, db)).get("/new").text
    cells = page.split('<li class="cell">')[1:]
    card = next(c for c in cells if "Singularity" in c)
    for price, url in (
        ("\u00a3420.00", "https://Kaioland.example/k"),
        ("\u00a3389.00", "https://FNC.example/f"),
    ):
        assert price in card and f'href="{url}"' in card
    assert "Kaioland" in card and "FNC" in card


def test_a_statue_whose_representative_is_dropped_meanwhile_is_mailed_by_another_member(
    pairs, monkeypatch
):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    settle = twins.settle

    def settle_then_drop(db_, picks):
        out = settle(db_, picks)  # reduced to one: the first shop's listing
        db_.run("UPDATE listings SET dropped = 1 WHERE key = ?", out[0]["key"])  # its page failed
        return out

    monkeypatch.setattr(sweep.twins, "settle", settle_then_drop)
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    html = mailed(db)
    assert "\u00a3389.00" in html and "\u00a3420.00" not in html
    assert db.one("SELECT mailed FROM listings WHERE key = 'f'")["mailed"]
    page = TestClient(create_app(s, db)).get("/new").text
    assert "\u00a3389.00" in page and "\u00a3420.00" not in page


@pytest.fixture
def crowd(shops):
    """Two Kaioland and three FNC listings, every pair a name candidate, none a photo match;
    the model never answers."""
    s, db, state = shops
    state["shops"] = {
        "Kaioland": [("1", "Other thing", "\u00a31")],
        "FNC": [("2", "Another", "\u00a32")],
    }
    sweep.run(db, s)
    state["same"] = None
    state["shops"]["Kaioland"] += [
        (f"k{n}", f"Singularity Link Zelda {w}", "\u00a31") for n, w in enumerate(("Alpha", "Beta"))
    ]
    state["shops"]["FNC"] += [
        (f"f{n}", f"Singularity Link Zelda {w}", "\u00a31")
        for n, w in enumerate(("Gamma", "Delta", "Epsilon"))
    ]
    return s, db, state


def test_the_cap_counts_calls_that_failed(crowd, monkeypatch):
    _, db, state = crowd
    monkeypatch.setenv("OKIMONO_TWIN_CAP", "1")
    sweep.run(db, config.load())
    assert len(state["questions"]) == 1


def test_a_pass_stops_asking_after_three_failures_in_a_row(crowd, caplog):
    s, db, state = crowd
    sweep.run(db, s)
    assert len(state["questions"]) == 3
    assert caplog.text.count("no more same-statue questions") == 1


def test_a_link_made_on_a_picture_that_became_a_placeholder_is_undone(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    sweep.run(db, s)
    assert db.one("SELECT COUNT(*) n FROM listings WHERE twin_of IS NOT NULL")["n"] == 1
    assert db.one("SELECT how FROM twin_links")["how"] == "photo"
    for n in range(3):  # later listings, none of them picks, use the same picture
        state["art"][f"x{n}.png"] = "k.png"
        state["shops"]["FNC"].append((f"x{n}", f"Unrelated {n}", "\u00a35.00"))
        state["model"][f"Unrelated {n}"] = (False, 0, "not for him")
    state["same"] = {"same": False}
    sweep.run(db, s)
    assert db.one("SELECT COUNT(*) n FROM listings WHERE twin_of IS NOT NULL")["n"] == 0
    assert subjects(state) == ["Okimono: 1 for you, 0 other new", "Okimono: 0 for you, 3 other new"]
    assert (
        db.one("SELECT COUNT(*) n FROM listings WHERE mailed IS NOT NULL AND liked >= 2")["n"] == 2
    )
    page = TestClient(create_app(s, db)).get("/new").text
    assert len([c for c in page.split('<li class="cell">') if "Singularity" in c]) == 2


def test_a_link_the_model_confirmed_survives_the_picture_becoming_a_placeholder(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    for n in range(3):
        state["art"][f"x{n}.png"] = "k.png"
        state["shops"]["FNC"].append((f"x{n}", f"Unrelated {n}", "\u00a35.00"))
        state["model"][f"Unrelated {n}"] = (False, 0, "not for him")
    sweep.run(db, s)  # five listings share the picture: only the model can link these two
    assert db.one("SELECT how FROM twin_links")["how"] == "model"
    assert twins.unlink_placeholders(db) == 0  # the pass itself leaves it: no re-linking
    assert db.one("SELECT COUNT(*) n FROM listings WHERE twin_of IS NOT NULL")["n"] == 1


def test_a_mailed_listing_renamed_as_its_twin_appears_is_not_announced_again_itself(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    state["shops"]["FNC"].pop()
    sweep.run(db, s)
    assert len(state["sent"]) == 1
    state["shops"]["Kaioland"][-1] = ("k", KAIO + " (restock)", "\u00a3420.00")  # renamed
    state["shops"]["FNC"].append(("f", FNC, "\u00a3389.00"))
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"] * 2  # the new shop is news
    assert ">FNC</a>" in mailed(db)
    page = TestClient(create_app(s, db)).get("/new").text
    card = next(c for c in page.split('<li class="cell">') if "Singularity" in c)
    assert "\u00a3420.00" in card and "\u00a3389.00" in card
    assert len([c for c in page.split('<li class="cell">') if "Singularity" in c]) == 1


def test_every_listing_of_a_statue_held_over_the_mail_limit_stays_held(pairs, monkeypatch):
    s, db, state = pairs
    monkeypatch.setattr(sweep, "MAX_PICKS", 1)
    state["art"] = {"f.png": "k.png"}
    state["shops"]["Kaioland"].append(("s", "Solo piece", "\u00a39.00"))
    state["model"]["Solo piece"] = (False, 3, "a favourite")
    sweep.run(db, s)  # one card fits: the solo piece; the statue in two shops waits
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    unseen = {
        r["key"]
        for r in db.all(
            "SELECT key FROM listings l WHERE NOT EXISTS (SELECT 1 FROM seen x"
            " WHERE x.source = l.source AND x.key = l.key)"
        )
    }
    assert unseen == {"k", "f"}
    db.run("UPDATE listings SET dropped = 1 WHERE key = 'k'")  # its own page drops it
    sweep.run(db, s)
    assert subjects(state)[1:] == ["Okimono: 1 for you, 0 other new"]
    assert "\u00a3389.00" in mailed(db)
    assert db.one("SELECT mailed FROM listings WHERE key = 'f'")["mailed"]


def test_a_photo_merge_is_split_off_alone_when_its_picture_becomes_a_placeholder(shops):
    s, db, state = shops
    state["shops"] = {
        "Kaioland": [("1", "Other thing", "\u00a31")],
        "FNC": [("2", "Another", "\u00a32")],
    }
    sweep.run(db, s)
    state["art"] = {"c.png": "a.png"}  # A and C show one picture; B shows its own
    state["shops"]["Kaioland"] += [
        ("a", "Quux Wibble", "\u00a31"),
        ("b", "Singularity Link Zelda Alpha", "\u00a32"),
    ]
    state["shops"]["FNC"].append(("c", "Singularity Link Zelda Gamma", "\u00a33"))
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    assert sorted(r["how"] for r in db.all("SELECT how FROM twin_links")) == ["model", "photo"]
    group = {r["key"]: r["twin_of"] for r in db.all("SELECT key, twin_of FROM listings")}
    assert group["a"] is None and group["b"] is not None and group["c"] is not None
    for n in range(3):  # three more listings use that picture: it is a placeholder
        state["art"][f"x{n}.png"] = "a.png"
        state["shops"]["FNC"].append((f"x{n}", f"Unrelated {n}", "\u00a35.00"))
        state["model"][f"Unrelated {n}"] = (False, 0, "not for him")
    sweep.run(db, s)
    ids = {r["key"]: r for r in db.all("SELECT id, key, twin_of FROM listings")}
    assert ids["a"]["twin_of"] is None and ids["c"]["twin_of"] == ids["b"]["id"]
    assert [r["how"] for r in db.all("SELECT how FROM twin_links")] == ["model"]
    assert subjects(state) == ["Okimono: 1 for you, 0 other new", "Okimono: 0 for you, 3 other new"]


def test_a_group_made_before_links_were_recorded_is_kept_as_confirmed(pairs):
    s, db, _ = pairs
    sweep.run(db, s)
    first = db.one("SELECT id FROM listings WHERE key = 'k'")["id"]
    db.run("UPDATE listings SET twin_of = ? WHERE key = 'f'", first)
    db.run("DROP TABLE twin_links")
    db = open_db(s.common.db_path)  # a restart: the migration keeps what was grouped
    assert [r["how"] for r in db.all("SELECT how FROM twin_links")] == ["model"]
    assert twins.unlink_placeholders(db) == 0
    assert db.one("SELECT twin_of FROM listings WHERE key = 'f'")["twin_of"] == first


def test_a_plural_of_a_liked_name_still_matches():
    assert profile.has("Dragon", "two dragons and a base")
    assert not profile.has("Dragon", "dragonfly")


def test_what_matches_the_likes_is_judged_before_the_cap_holds_the_rest(env, monkeypatch):
    monkeypatch.setenv("OKIMONO_JUDGE_CAP", "1")
    s, db, state = env
    s = config.load()
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3", item("4", "Monsters Dragons")]
    sweep.run(db, s)
    assert state["asked"] == ["Monsters Dragons"]


def test_the_model_is_given_room_to_answer(tmp_path, monkeypatch):
    db = open_db(tmp_path / "t.db")
    room = []
    monkeypatch.setattr(judge.llm_cache, "ask", lambda *a, **k: room.append(a[4]))
    judge.listing(None, None, PROFILE, "Item", "Shop", [], None)
    judge.gallery(None, LLM("https://llm.example.test", "k", "m"), "Item", [b"x"])
    monkeypatch.setattr(judge.llm_cache, "key", lambda *a: "")
    asked = ("Shop", "Item", b"x")
    judge.same(db, LLM("https://llm.example.test", "k", "m"), asked, asked)
    assert room == [1500, 1500, 1500]


def test_a_mail_lists_the_franchises_named_first_in_their_order():
    prof = profile.clean(
        {
            "first": ["Robots", "Wizards"],
            "aliases": {"Robots": ["robot", "mecha"]},
            "characters": {"Wizards": ["Merlin"]},
        }
    )
    assert profile.rank("Big Mecha Statue", prof) == 0
    assert profile.rank("Merlin 1/4", prof) == 1
    assert profile.rank("A dragon", prof) == 2
    assert profile.rank("anything", profile.clean({})) == 0  # no order set: by liking alone


def test_picks_are_put_in_that_order_before_by_liking_and_tags_count():
    prof = profile.clean({"first": ["Pok\u00e9mon"]})
    plain = {"name": "A", "tags": "[]", "url": "", "liked": 3}
    tagged = {"name": "B", "tags": json.dumps(["Pok\u00e9mon"]), "url": "", "liked": 2}
    assert sweep.in_order([plain, tagged], prof) == [tagged, plain]


def test_the_same_picture_among_the_other_listings_is_one_card_and_no_question(pairs):
    s, db, state = pairs
    state["art"] = {"f.png": "k.png"}
    state["model"] = {KAIO: (False, 1, "not his character"), FNC: (False, 1, "not his")}
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 0 for you, 1 other new"]
    assert state["questions"] == [] and singularity_titles(mailed(db)) == 1
    assert "\u00a3420.00" in mailed(db) and "\u00a3389.00" in mailed(db)  # both shops shown
    assert db.one("SELECT COUNT(*) n FROM listings WHERE mailed IS NOT NULL")["n"] == 2


def test_a_statue_that_is_not_a_pick_is_one_card_too(pairs):
    s, db, state = pairs
    state["model"] = {KAIO: (False, 0, "not for you"), FNC: (False, 0, "not for you")}
    sweep.run(db, s)  # two photos, so only the model can tell
    assert subjects(state) == ["Okimono: 0 for you, 1 other new"]
    assert len(state["questions"]) == 1 and singularity_titles(mailed(db)) == 1
    assert "\u00a3420.00" in mailed(db) and "\u00a3389.00" in mailed(db)


def test_the_picks_are_asked_about_before_the_other_listings(pairs, monkeypatch):
    _, db, state = pairs
    state["shops"]["Kaioland"].insert(0, ("a", "Alpha Studio Robot", "\u00a31"))
    state["shops"]["FNC"].insert(0, ("b", "Alpha Studio Robot Deluxe", "\u00a32"))
    state["model"] = {
        n: (False, 0, "") for n in ("Alpha Studio Robot", "Alpha Studio Robot Deluxe")
    }
    monkeypatch.setenv("OKIMONO_TWIN_CAP", "1")
    sweep.run(db, config.load())
    assert len(state["questions"]) == 1 and "Singularity" in state["questions"][0]


def test_other_listings_do_not_crowd_a_pick_out_of_the_question(pairs):
    s, db, state = pairs
    state["shops"]["Kaioland"] = [(f"o{n}", KAIO, "\u00a31") for n in range(4)]
    state["shops"]["FNC"].pop()
    state["model"] = {KAIO: (False, 0, "not for you")}
    sweep.run(db, s)  # four older listings with the pick's name, none a pick
    state["model"], state["same"] = {}, {"same": False}
    state["shops"]["Kaioland"].append(("k", KAIO + " Deluxe", "\u00a3420.00"))
    state["shops"]["FNC"].append(("f", FNC, "\u00a3389.00"))
    sweep.run(db, s)
    assert sum('Deluxe"' in q for q in state["questions"]) == 1


def test_a_statue_gives_the_reason_of_the_listing_that_made_it_a_pick(pairs):
    s, db, state = pairs
    state["model"] = {KAIO: (False, 1, "not a character you collect"), FNC: (False, 3, "for you")}
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    assert "for you" in mailed(db) and "not a character you collect" not in mailed(db)
    head = db.one("SELECT id FROM listings WHERE key = 'k'")["id"]
    page = TestClient(create_app(s, db)).get(f"/listing/{head}").text
    assert "not a character you collect" not in page


def test_a_new_shop_of_a_mailed_pick_is_a_pick_in_the_mail_and_on_today(pairs):
    s, db, state = pairs
    f = state["shops"]["FNC"].pop()
    sweep.run(db, s)
    state["model"] = {FNC: (False, 0, "not for you")}
    state["shops"]["FNC"].append(f)
    state["shops"]["Kaioland"].append(("z", "Plain Thing", "\u00a37.00"))
    profile.save(db, PROFILE | {"first": ["Singularity"]})
    sweep.run(db, s)
    assert subjects(state)[1:] == ["Okimono: 2 for you, 0 other new"]
    html = mailed(db)  # and it keeps the place its franchise has
    assert html.index("Singularity") < html.index("Plain Thing")


def test_a_mail_does_not_give_a_shop_its_baseline(pairs):
    s, db, _ = pairs
    db.run("DELETE FROM seen_sources WHERE source = 'FNC'")
    db.run("DELETE FROM seen WHERE source = 'FNC'")
    prof = profile.load(db) | {"ratings": []}
    items = [i for n, read in sweep.sources.jobs() for i in read() if i.name in (KAIO, FNC)]
    for i, n in zip(items, ("Kaioland", "FNC")):
        i.source = n
    sweep.store(db, items)
    model = sweep.LLM("", "", "")
    sorted_ = sweep.judge_new(db, s, model, prof, items)
    sweep.one_per_statue(db, s, model, sorted_, True)
    assert sweep.deliver(db, s, sorted_, True) == "sent"
    assert not sweep.seen.baselined(db, "FNC")
    fresh = sweep.seen.fresh(db, "Kaioland", ["k"])
    assert isinstance(fresh, list) and not fresh


def test_a_held_listing_mailed_as_another_shop_of_a_pick_is_not_mailed_again(pairs, monkeypatch):
    s, db, state = pairs
    state["shops"]["FNC"].pop()
    state["model"] = {KAIO: (False, 1, "not for you")}
    state["mail"] = "failed: refused"
    sweep.run(db, s)  # judged, but its mail failed, so it is still new
    state["mail"] = "sent"
    state["shops"]["FNC"].append(("f", KAIO + " Dragon", "\u00a3389.00"))
    monkeypatch.setattr(
        sweep.profile, "score", lambda name, *_: (int("Dragon" in name), [])
    )  # the new pick is asked about first, and the cap holds the old one
    monkeypatch.setenv("OKIMONO_JUDGE_CAP", "1")
    sweep.run(db, config.load())
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    assert "\u00a3420.00" in mailed(db) and db.get(sweep.HELD, None) == []
    sweep.run(db, s)
    assert len(state["sent"]) == 1


def test_a_listing_mailed_while_its_own_shop_was_down_is_not_mailed_again(pairs, monkeypatch):
    s, db, state = pairs
    f = state["shops"]["FNC"].pop()
    state["model"] = {KAIO: (False, 1, "not for you")}
    state["mail"] = "failed: refused"
    sweep.run(db, s)
    state["mail"] = "sent"
    state["shops"]["FNC"].append(f)
    jobs = sweep.sources.jobs
    monkeypatch.setattr(sweep.sources, "jobs", lambda: [j for j in jobs() if j[0] == "FNC"])
    sweep.run(db, s)  # a pick at the other shop takes it along
    assert subjects(state) == ["Okimono: 1 for you, 0 other new"]
    assert "\u00a3420.00" in mailed(db)
    monkeypatch.setattr(sweep.sources, "jobs", jobs)
    sweep.run(db, s)
    assert len(state["sent"]) == 1


def test_a_pair_of_picks_is_asked_about_before_a_mixed_pair(pairs, monkeypatch):
    s, db, state = pairs
    old, pick = "Alpha Studio Robot", "Alpha Studio Robot Deluxe"
    new = state["shops"]["FNC"].pop(), state["shops"]["Kaioland"].pop()
    state["shops"]["FNC"].append(("o", old, "\u00a31"))
    state["model"] = {old: (False, 0, "")}
    sweep.run(db, s)
    state["shops"]["Kaioland"] += [("a", pick, "\u00a32"), new[1]]
    state["shops"]["FNC"].append(new[0])
    monkeypatch.setenv("OKIMONO_TWIN_CAP", "1")
    sweep.run(db, config.load())
    assert len(state["questions"]) == 1 and "Singularity" in state["questions"][0]


def test_a_mail_carries_no_shop_status_and_the_runs_page_says_what_is_held(env, monkeypatch):
    s, db, state = env
    sent = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a: sent.append(a[5] + a[6]) or "sent")
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3", "4"]
    state["model"] = {"Item 4": None}
    sweep.run(db, s)
    said = "The model did not answer for 1 new listing(s)"
    assert "Item 3" in sent[0] and said not in sent[0] and "Shop: " not in sent[0]
    client = TestClient(create_app(s, db))
    assert said in client.get("/runs").text
    state["model"] = {}
    sweep.run(db, s)
    assert said not in client.get("/runs").text


def test_the_model_is_told_to_write_to_him_as_you():
    assert 'in the second person ("a character you collect"): never "he"' in judge.JUDGE


def test_twins_links_other_listings_already_stored_by_photo_alone(pairs):
    s, db, state = pairs
    state["same"] = None  # the model was down during the sweep
    state["model"] = {KAIO: (False, 1, "not his character"), FNC: (False, 1, "not his")}
    sweep.run(db, s)
    assert subjects(state) == ["Okimono: 0 for you, 2 other new"]
    k, f = (db.one("SELECT id FROM listings WHERE key = ?", x)["id"] for x in "kf")
    db.run(
        "UPDATE listings SET photo_hash = (SELECT photo_hash FROM listings WHERE id = ?)"
        " WHERE id = ?",
        k,
        f,
    )
    asked = len(state["questions"])
    assert sweep.pair_up(db, s, 10) == "twins: 1 linked" and len(state["questions"]) == asked


def test_the_photo_saved_is_the_one_without_white_bars(env, monkeypatch):
    from PIL import Image  # pylint: disable=import-outside-toplevel

    s, db, _ = env
    sweep.run(db, s)
    inner = Image.effect_noise((457, 640), 60)
    barred = Image.new("RGB", (640, 640), "white")
    barred.paste(inner.convert("RGB"), (91, 0))
    s.img_dir.mkdir(parents=True, exist_ok=True)
    barred.save(s.img_dir / ("f" * 24 + ".jpg"), "JPEG")
    monkeypatch.setattr(sweep.images, "download", lambda *a, **k: "f" * 24 + ".jpg")
    row = dict(db.one("SELECT * FROM listings WHERE key = '1'"))
    row["image"] = "https://shop.example/1.jpg"
    name = sweep.photo(db, s, row | {"photo": ""})
    assert name != "f" * 24 + ".jpg"
    assert db.one("SELECT photo FROM listings WHERE key = '1'")["photo"] == name


def test_an_uploaded_photo_is_never_replaced_by_an_imported_link(env):
    _, db, _ = env
    link, newer = "https://img.example.test/a.jpg", "https://img.example.test/b.jpg"
    owed = "SELECT id FROM piece_photos WHERE url != '' AND fetched != url"  # what is fetched next
    photos.give(db, "K1", "mine.jpg")  # a piece that had no link
    photos.links(db, {"K2": link})
    db.run("UPDATE piece_photos SET photo = 'shop.jpg', fetched = url WHERE id = 'K2'")
    photos.give(db, "K2", "mine.jpg")  # over a photo a link brought
    assert photos.links(db, {"K1": link, "K2": newer}) == 0
    assert db.all(owed) == []
    # a photo that came from a link still gives way to a newer link
    photos.links(db, {"K3": link})
    db.run("UPDATE piece_photos SET photo = 'shop.jpg', fetched = url WHERE id = 'K3'")
    assert photos.links(db, {"K3": newer}) == 1
    assert [r["id"] for r in db.all(owed)] == ["K3"]
