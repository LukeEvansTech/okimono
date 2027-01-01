"""One shop or one listing the sweep cannot handle does not cost the others: what is recorded,
what is held and what the Runs page says. Every name and number here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import pytest
import test_app
from fastapi.testclient import TestClient
from fieldkit import collect, runs
from okimono import profile, sweep
from okimono.web import create_app

env = test_app.env  # the shops, the model and the mail stubbed
item, subjects = test_app.item, test_app.subjects
ONE = "Okimono: 1 for you, 0 other new"
UNCHECKED = "The keywords could not be checked on 1 new listing(s)"


def last_run(db, run_id):
    run = db.one("SELECT status, alerts FROM runs WHERE id = ?", run_id)
    return run["status"], run["alerts"]


def refuse_keywords(monkeypatch, refused):
    """The keyword pass raises for the listing of this name, and reads every other."""
    score = profile.score

    def read(name, *rest):
        if name == refused:
            raise ValueError("private text")
        return score(name, *rest)

    monkeypatch.setattr(sweep.profile, "score", read)
    return lambda: monkeypatch.setattr(sweep.profile, "score", score)


def test_a_shop_that_cannot_be_stored_does_not_cost_the_others(env, monkeypatch):
    s, db, state = env
    other = [item("a", "Red Robot")]
    shop = sweep.sources.jobs
    monkeypatch.setattr(sweep.sources, "jobs", lambda: [("Other", lambda: list(other)), *shop()])
    sweep.run(db, s)
    other.append(item("b", "Blue Robot"))
    state["shop"] = ["1", "2", "3"]
    store = sweep.store

    def refuse(into, items):
        if items[0].source == "Other":
            raise ValueError("private text")
        store(into, items)

    monkeypatch.setattr(sweep, "store", refuse)
    run_id = sweep.run(db, s)
    assert runs.coverage(db, run_id) == ["Other: FAILED (ValueError)", "Shop: ok, 3 listings"]
    assert last_run(db, run_id) == ("partial", "sent")
    assert state["asked"] == ["Item 3"] and subjects(state) == [ONE]
    assert db.one("SELECT judged FROM listings WHERE key = '3'")["judged"]
    monkeypatch.setattr(sweep, "store", store)
    sweep.run(db, s)  # nothing of the refused shop was marked seen
    assert state["asked"] == ["Item 3", "Blue Robot"] and subjects(state) == [ONE] * 2


def test_a_shop_whose_new_listings_cannot_be_told_is_recorded_as_failed(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3"]
    fresh = sweep.seen.fresh

    def refuse(*_):
        raise ValueError("private text")

    monkeypatch.setattr(sweep.seen, "fresh", refuse)
    run_id = sweep.run(db, s)
    assert runs.coverage(db, run_id) == ["Shop: FAILED (ValueError)"]
    assert last_run(db, run_id)[0] == "failed" and state["sent"] == []
    monkeypatch.setattr(sweep.seen, "fresh", fresh)
    sweep.run(db, s)
    assert subjects(state) == [ONE]


def test_a_listing_the_keywords_cannot_read_is_held_and_judged_at_the_next_sweep(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3", "4"]
    restore = refuse_keywords(monkeypatch, "Item 3")
    assert last_run(db, sweep.run(db, s)) == ("success", "sent")
    assert state["asked"] == ["Item 4"] and subjects(state) == [ONE]
    client = TestClient(create_app(s, db))
    assert UNCHECKED in client.get("/runs").text
    assert "Item 3" not in client.get("/new").text
    restore()
    sweep.run(db, s)
    assert state["asked"] == ["Item 4", "Item 3"] and subjects(state) == [ONE] * 2
    assert UNCHECKED not in client.get("/runs").text


def test_a_sweep_that_only_held_a_listing_does_not_blame_the_model(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", "3"]
    refuse_keywords(monkeypatch, "Item 3")
    assert last_run(db, sweep.run(db, s)) == ("success", "nothing new")
    assert state["asked"] == [] and state["sent"] == []


def test_a_renamed_listing_the_keywords_cannot_read_stays_hidden_until_they_can(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] = ["1", "2", item("3", "Turtle")]
    sweep.run(db, s)
    client = TestClient(create_app(s, db))
    assert "Turtle" in client.get("/new").text
    state["shop"] = ["1", "2", item("3", "Turtle in a new pose")]
    restore = refuse_keywords(monkeypatch, "Turtle in a new pose")
    assert last_run(db, sweep.run(db, s)) == ("success", "nothing new")
    assert "Turtle" not in client.get("/new").text
    restore()
    sweep.run(db, s)
    assert state["asked"] == ["Turtle", "Turtle in a new pose"]
    assert "Turtle in a new pose" in client.get("/new").text


def test_the_runs_page_says_how_many_listings_a_shops_read_left_out(env):
    s, db, state = env
    sweep.run(db, s)
    said = "Shop: 1 listing(s) dropped: malformed."
    client = TestClient(create_app(s, db))
    assert said not in client.get("/runs").text
    state["shop"] = ["1", "2", "3", collect.Item("4", "Item 4", "https://[x")]
    run_id = sweep.run(db, s)
    assert last_run(db, run_id) == ("success", "sent") and subjects(state) == [ONE]
    assert runs.coverage(db, run_id) == ["Shop: ok, 3 listings"]
    assert said in client.get("/runs").text
    state["shop"] = ["1", "2", "3"]
    sweep.run(db, s)
    assert said not in client.get("/runs").text


def test_a_change_after_the_display_name_counts_for_a_verdict(env):
    s, db, state = env
    sweep.run(db, s)
    prefix = "A" * collect.MAX_NAME
    state["shop"] = [item("3", prefix + " blue"), item("4", prefix + " cast off")]
    sweep.run(db, s)
    assert state["asked"] == [prefix]
    assert db.one("SELECT dropped FROM listings WHERE key = '4'")["dropped"]
    state["shop"] = [item("3", prefix + " green")]
    sweep.run(db, s)
    assert state["asked"] == [prefix, prefix]
    state["shop"] = [item("3", prefix + " Villain")]
    sweep.run(db, s)
    assert db.one("SELECT dropped FROM listings WHERE key = '3'")["dropped"]
    assert state["asked"] == [prefix, prefix]


def test_the_backlog_keeps_the_full_name_check(env):
    s, db, state = env
    state["shop"] = [item("1", "A" * collect.MAX_NAME + " Villain")]
    sweep.run(db, s)
    sweep.backlog(db, s, 5)
    assert state["asked"] == []
    assert db.one("SELECT dropped FROM listings WHERE key = '1'")["dropped"]


@pytest.mark.parametrize("field", ["never", "exclude"])
def test_an_off_page_retry_waits_for_the_full_name_after_an_edit(env, field):
    s, db, state = env
    sweep.run(db, s)
    prefix = "A" * collect.MAX_NAME
    long_name = item("3", prefix + " blue")
    state["shop"], state["mail"] = [long_name], "failed: SMTPConnectError"
    sweep.run(db, s)
    profile.save(db, profile.load(db) | {field: ["blue"]})
    state["shop"], state["mail"] = ["1"], "sent"
    sweep.run(db, s)
    assert state["asked"] == [prefix] and not state["sent"]
    assert sweep.seen.fresh(db, "Shop", ["3"]) == ["3"]
    state["shop"] = [long_name]
    sweep.run(db, s)
    assert db.one("SELECT dropped FROM listings WHERE key = '3'")["dropped"]
    assert state["asked"] == [prefix] and not state["sent"]


def test_an_off_page_rename_waits_for_the_new_rules(env):
    s, db, state = env
    sweep.run(db, s)
    prefix = "A" * collect.MAX_NAME
    state["shop"] = [item("3", prefix + " blue")]
    sweep.run(db, s)
    state["shop"], state["model"] = [item("3", prefix + " red")], {prefix: None}
    sweep.run(db, s)
    profile.save(db, profile.load(db) | {"never": ["red"]})
    state["shop"], state["model"] = ["1"], {}
    sweep.run(db, s)
    assert state["asked"] == [prefix, prefix]
    assert db.one("SELECT judged FROM listings WHERE key = '3'")["judged"] is None
    state["shop"] = [item("3", prefix + " red")]
    sweep.run(db, s)
    assert db.one("SELECT dropped FROM listings WHERE key = '3'")["dropped"]


def test_a_backlog_edit_holds_both_waiting_and_unsent_names_until_a_read(env):
    s, db, state = env
    prefix = "A" * collect.MAX_NAME
    state["shop"] = [item("1", prefix + " blue"), item("2", prefix + " red")]
    sweep.run(db, s)
    state["mail"] = "failed: SMTPConnectError"
    assert sweep.backlog(db, s, 1).endswith("mail failed: SMTPConnectError")
    profile.save(db, profile.load(db) | {"exclude": ["blue"]})
    state["mail"] = "sent"
    sweep.backlog(db, s, 5)
    assert state["asked"] == [prefix] and not state["sent"]
    assert [r["key"] for r in db.all(sweep.OWED, -1)] == ["1"]
    assert [r["key"] for r in db.all(sweep.WAITING)] == ["2"]
    sweep.run(db, s)
    sweep.backlog(db, s, 5)
    assert subjects(state) == [ONE]
    assert db.one("SELECT dropped FROM listings WHERE key = '1'")["dropped"]
    assert db.one("SELECT mailed FROM listings WHERE key = '2'")["mailed"]


def test_old_names_at_the_limit_wait_but_complete_names_can_be_checked(env):
    s, db, state = env
    prefix = "A" * collect.MAX_NAME
    state["shop"] = [item("1", prefix), "2"]
    sweep.run(db, s)
    db.run("UPDATE listings SET name_check = NULL")  # rows from before the migration
    sweep.backlog(db, s, 5)
    assert state["asked"] == ["Item 2"]
    assert [r["key"] for r in db.all(sweep.WAITING)] == ["1"]
    sweep.run(db, s)  # the shop confirms the name was exactly that length
    sweep.backlog(db, s, 5)
    assert state["asked"] == ["Item 2", prefix]


def test_an_older_shop_cannot_join_a_pick_with_an_outdated_name_check(env):
    s, db, state = env
    prefix = "A" * collect.MAX_NAME
    state["shop"] = [item("1", prefix + " blue"), "2"]
    sweep.run(db, s)
    state["mail"] = "failed: SMTPConnectError"
    sweep.backlog(db, s, 5)
    old, new = db.all("SELECT * FROM listings ORDER BY id")
    sweep.twins.link(db, old, new, "model")
    profile.save(db, profile.load(db) | {"never": ["blue"]})
    state["mail"] = "sent"
    sweep.backlog(db, s, 5)
    assert subjects(state) == [ONE]
    assert db.get(sweep.LAST_MAIL, {})["ids"] == [new["id"]]
    assert db.one("SELECT mailed FROM listings WHERE key = '1'")["mailed"] is None


@pytest.mark.parametrize("liked", [1, 2])
def test_grouped_mail_checks_each_shop_again_after_selection(env, monkeypatch, liked):
    s, db, state = env
    sweep.run(db, s)
    prefix = "A" * collect.MAX_NAME
    state["shop"] = ["3", item("4", prefix + " blue")]
    state["model"] = {name: (False, liked, "") for name in ("Item 3", prefix)}
    settle = sweep.twins.settle

    def edit(db_, rows):
        sweep.twins.link(db_, rows[0], rows[1], "model")
        profile.save(db_, profile.load(db_) | {"never": ["blue"]})
        return settle(db_, rows)

    monkeypatch.setattr(sweep.twins, "settle", edit)
    sweep.run(db, s)
    shown = db.one("SELECT id FROM listings WHERE key = '3'")["id"]
    assert db.get(sweep.LAST_MAIL, {})["ids"] == [shown]
    assert sweep.seen.fresh(db, "Shop", ["3", "4"]) == ["4"]


def test_a_past_exclusion_waits_for_a_fresh_check_before_it_can_drop_a_listing(env):
    s, db, state = env
    prefix = "A" * collect.MAX_NAME
    state["shop"] = [item("1", prefix + " Villain")]
    sweep.run(db, s)
    profile.save(db, profile.load(db) | {"never": []})
    sweep.backlog(db, s, 5)
    assert not state["asked"] and db.all(sweep.WAITING)
    sweep.run(db, s)
    sweep.backlog(db, s, 5)
    assert state["asked"] == [prefix] and subjects(state) == [ONE]


def test_a_backlog_verdict_cannot_follow_a_rename_after_the_display_limit(env):
    s, db, state = env
    prefix = "A" * collect.MAX_NAME
    state["shop"] = [item("1", prefix + " red")]
    sweep.run(db, s)
    before = dict(db.one(sweep.WAITING))
    state["shop"] = [item("1", prefix + " blue")]
    sweep.run(db, s)
    assert not sweep.record_same(db, before, sweep.stored_item(before), (False, 2, ""))
    assert db.all(sweep.WAITING)


@pytest.mark.parametrize("backlog", [True, False])
def test_an_edit_during_judging_holds_the_current_and_next_long_name(env, monkeypatch, backlog):
    s, db, state = env
    prefix = "A" * collect.MAX_NAME
    if not backlog:
        sweep.run(db, s)
    state["shop"] = [item("3", prefix + " blue"), item("4", prefix + " green")]
    listing = sweep.judge.listing

    def edit(*args):
        profile.save(db, profile.load(db) | {"never": ["blue", "green"]})
        return listing(*args)

    monkeypatch.setattr(sweep.judge, "listing", edit)
    sweep.run(db, s)
    if backlog:
        assert "failed" not in sweep.backlog(db, s, 5)
        assert "2 awaiting a fresh shop read" in sweep.backlog(db, s, 5)
    else:
        assert sweep.seen.fresh(db, "Shop", ["3", "4"]) == ["3", "4"]
    assert state["asked"] == [prefix] and not state["sent"]
    assert not db.all("SELECT id FROM listings WHERE judged IS NOT NULL")


def test_a_cut_word_is_not_an_exclusion_but_tags_and_links_still_count(env):
    s, db, state = env
    sweep.run(db, s)
    prefix = "A" * (collect.MAX_NAME - len(" Villain")) + " Villain"
    plain, tagged, linked = [item(key, prefix + "ous") for key in ("3", "4", "5")]
    tagged.tags = ["Villain"]
    linked.url += "/Villain"
    state["shop"] = [plain, tagged, linked]
    sweep.run(db, s)
    assert state["asked"] == [prefix]
    hidden = db.all("SELECT key FROM listings WHERE dropped ORDER BY key")
    assert [r["key"] for r in hidden] == ["4", "5"]


def test_every_shop_says_whether_it_works(env):
    s, db, _ = env
    sweep.run(db, s)
    client = TestClient(create_app(s, db))
    assert "See each source" in client.get("/runs").text
    assert "Shop" in client.get("/runs/sources").text
    shop = client.get("/api/v1/source-health/shop").json()
    assert shop["state"] == "ok" and shop["latest"] > 0
    assert 'fieldkit_source_state{source="Shop",state="ok"} 1' in client.get("/metrics").text
