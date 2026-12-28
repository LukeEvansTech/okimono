"""Listings that wait for a verdict or a mail are taken up a bounded number per sweep, and every
one is reached. Every name and number here is made up."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import datetime as dt
import re
from collections import Counter

import pytest
import test_app
from fastapi.testclient import TestClient
from fieldkit import collect
from okimono import config, profile, queued, sweep
from okimono.web import create_app

env = test_app.env  # the shops, the model and the mail stubbed
item, subjects = test_app.item, test_app.subjects


@pytest.fixture
def days(env, monkeypatch):
    """One sweep a day: ``sweep_(shop, cap)`` moves the clock on a day, sweeps, and returns the
    names the model was asked about."""
    _, db, state = env
    start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=60)
    state["day"] = 0

    def now():
        return (start + dt.timedelta(days=state["day"])).strftime(sweep.runs.FORMAT)

    monkeypatch.setattr(sweep.runs, "now", now)

    def sweep_(shop, cap):
        monkeypatch.setenv("OKIMONO_JUDGE_CAP", str(cap))
        state["day"] += 1
        state["shop"] = shop
        before = len(state["asked"])
        assert sweep.run(db, config.load())
        return state["asked"][before:]

    sweep_(["1"], 80)  # the baseline
    return db, state, sweep_


def unseen(db):
    return queued.unseen(db, "Shop")


def told(state):
    """How many listings the mails carried in all."""
    return sum(int(n) for x in subjects(state) for n in re.findall(r"\d+", x))


def names(*keys):
    return [f"Item {k}" for k in keys]


def test_a_backlog_several_times_the_cap_is_worked_off_with_nothing_lost_or_repeated(
    env, days, monkeypatch
):
    db, state, sweep_ = days
    taken = []
    pending = queued.pending

    def counted(*args):
        taken.append(pending(*args))
        return taken[-1]

    monkeypatch.setattr(sweep.queued, "pending", counted)
    assert len(sweep_(["1", *map(str, range(10, 25))], 3)) == 3
    client = TestClient(create_app(env[0], db))
    assert unseen(db) == 12
    for left in (9, 6, 3, 0):
        assert len(sweep_(["1"], 3)) == 3  # the shop shows none of them any more
        assert unseen(db) == left
        said = f"{left} more new listing(s) are held over" in client.get("/runs").text
        assert said == bool(left)
    assert [len(x) for x in taken] == [0, 3, 3, 3, 3]
    assert state["asked"] == names(*range(10, 25))  # each once, the oldest first
    assert told(state) == 15
    assert db.one("SELECT COUNT(*) n FROM listings WHERE mailed IS NOT NULL")["n"] == 15
    assert sweep_(["1"], 3) == [] and told(state) == 15


def test_listings_with_no_answer_do_not_keep_those_behind_them_waiting(days):
    db, state, sweep_ = days
    state["model"] = dict.fromkeys(names(10, 11, 12))
    assert sweep_(["1", *map(str, range(10, 18))], 2) == names(10, 11)
    assert sweep_(["1"], 2) == names(12, 13)
    assert sweep_(["1"], 2) == names(14, 15)
    assert sweep_(["1"], 2) == names(16, 17)
    assert sweep_(["1"], 2) == names(10, 11)  # still new, and asked about again in turn
    assert unseen(db) == 3 and told(state) == 5
    state["model"] = {}
    assert sweep_(["1"], 2) == names(12, 10)
    assert sweep_(["1"], 2) == names(11)
    assert unseen(db) == 0 and told(state) == 8


def test_a_backlog_whose_mail_failed_is_mailed_whole_once_mail_works(days):
    db, state, sweep_ = days
    state["mail"] = "failed: relay down"
    for shop in (["1", *map(str, range(10, 17))], ["1"], ["1"], ["1"]):
        sweep_(shop, 2)
    assert Counter(state["asked"]) == Counter(names(*range(10, 17), 10))
    assert unseen(db) == 7 and not state["sent"]
    state["mail"] = "sent"
    for _ in range(4):
        sweep_(["1"], 2)
    assert unseen(db) == 0 and told(state) == 7
    assert sweep_(["1"], 2) == []


@pytest.mark.parametrize("cap", [1, 2, 3])
def test_newer_listings_that_match_the_likes_do_not_keep_an_old_one_waiting(days, cap):
    db, state, sweep_ = days
    liked = [item(f"n{n}", f"Monsters Dragon {n}") for n in range(20 * cap)]
    asked = sweep_(["1", "old", *liked[:cap]], cap)
    assert "Item old" not in asked  # what matches the likes comes first
    for day in range(1, queued.LONG_DAYS + 3):
        asked = sweep_(["1", *liked[day * cap : (day + 1) * cap]], cap)
        assert len(asked) == cap
    assert state["asked"].count("Item old") == 1
    assert db.one("SELECT mailed FROM listings WHERE key = 'old'")["mailed"]


@pytest.mark.parametrize("cap", [1, 2])
def test_renamed_listings_over_the_cap_are_all_judged_again(days, cap):
    db, state, sweep_ = days
    keys = [f"r{n}" for n in range(5)]
    sweep_(["1", *keys], 80)
    renamed = [item(k, f"New name {k}") for k in keys]
    asked = sweep_(["1", *renamed], cap)
    for n in range(20):  # and there is always as much that is new
        got = sweep_(["1", *(f"n{n}-{x}" for x in range(cap))], cap)
        assert len(got) == cap
        asked += got
    assert Counter(x for x in asked if x.startswith("New name")) == Counter(i.name for i in renamed)
    assert not db.all("SELECT 1 FROM listings WHERE judged IS NULL AND judged_as != ''")
    assert told(state) == db.one("SELECT COUNT(*) n FROM listings WHERE mailed IS NOT NULL")["n"]


def test_a_renamed_listing_that_is_still_new_is_asked_about_once_a_sweep(days):
    db, state, sweep_ = days
    state["mail"] = "failed: relay down"
    sweep_(["1", "10"], 80)
    state["model"] = {"New name": None}
    assert sweep_(["1", item("10", "New name")], 80) == ["New name"]
    assert sweep_(["1"], 80) == ["New name"]
    state["model"], state["mail"] = {}, "sent"
    assert sweep_(["1"], 80) == ["New name"]
    assert unseen(db) == 0 and told(state) == 1


def test_under_the_cap_every_waiting_listing_is_taken_up_the_likes_first(days):
    db, state, sweep_ = days
    state["mail"] = "failed: relay down"
    sweep_(["1", "10", "11", item("12", "Monsters Dragon")], 80)
    state["day"] += 30
    assert sweep_(["1", "13"], 4) == ["Monsters Dragon", *names(13, 10, 11)]
    assert unseen(db) == 4 and db.get(sweep.HELD, None) == []


def test_a_preview_leaves_the_queue_as_it_was(env, days):
    db, _, sweep_ = days
    sweep_(["1", "10", "11", "12"], 1)
    before = [tuple(r) for r in db.all("SELECT key, queued FROM listings ORDER BY id")]
    sweep.run(db, env[0], sample=2)
    assert [tuple(r) for r in db.all("SELECT key, queued FROM listings ORDER BY id")] == before


def test_a_listing_held_for_its_full_name_goes_to_the_back(days):
    db, state, sweep_ = days
    long_name = item("10", "A" * collect.MAX_NAME + " blue")
    sweep_(["1", long_name, *map(str, range(11, 14)), item("9", "Monsters Dragon")], 1)
    profile.save(db, profile.load(db) | {"never": ["blue"]})
    for _ in range(4):
        sweep_(["1"], 1)
    assert state["asked"] == ["Monsters Dragon", *names(11, 12, 13)]
    assert queued.unseen(db, "Shop") == 1


def test_listings_that_waited_long_leave_half_of_the_calls_to_what_matches_the_likes(days):
    _, state, sweep_ = days
    sweep_(["1", *map(str, range(10, 20))], 2)
    state["day"] += 30
    liked = [item(f"n{n}", f"Monsters Dragon {n}") for n in range(3)]
    asked = sweep_(["1", *liked], 4)
    assert asked == [*names(12, 13), "Monsters Dragon 0", "Monsters Dragon 1"]


def test_renamed_listings_with_no_answer_do_not_keep_those_behind_them_waiting(days):
    db, state, sweep_ = days
    keys = [f"r{n}" for n in range(5)]
    sweep_(["1", *keys], 80)
    assert sweep_(["1", *(item(k, f"New name {k}") for k in keys)], 0) == []
    assert [i.key for i in queued.unjudged(db, "Shop", {"1"}, 2)] == keys[:2]  # no more are read
    state["model"] = dict.fromkeys(["New name r0", "New name r1"])
    assert sweep_(["1"], 2) == ["New name r0", "New name r1"]
    assert sweep_(["1"], 2) == ["New name r2", "New name r3"]
    assert sweep_(["1"], 2) == ["New name r4", "New name r0"]
