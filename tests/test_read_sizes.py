"""Each sweep ends with one log line that counts the feeds read so far by size."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import json
import logging
from contextlib import nullcontext

import test_app
from fieldkit import collect, read_sizes, runs
from okimono import sweep

env = test_app.env  # the shops, the model and the mail stubbed
START = "reads by size since the start: "
FEED = json.dumps(
    [{"id": 1, "name": "Turtle", "permalink": "https://shop.example/product/turtle"}]
).encode()


def test_only_a_sweep_logs_the_sizes_and_the_counts_carry_on(env, monkeypatch, caplog):
    s, db, _ = env
    read_sizes.reset()  # the counts of any test before this one
    # fieldkit's own reader, without curl and with its network calls replaced.
    monkeypatch.setattr(collect.shutil, "which", lambda _name: None)
    monkeypatch.setattr(collect.net, "open_public", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(collect.net, "read_public", lambda *_a, **_kw: FEED)
    shop = [("Shop", lambda: collect.woo("https://shop.example"))]
    monkeypatch.setattr(sweep.sources, "jobs", lambda: shop)

    def said():
        return [m.removeprefix(START) for m in caplog.messages if m.startswith(START)]

    with caplog.at_level(logging.INFO, logger="okimono.sweep"):
        sweep.run(db, s)  # a shop's feed is read as two pages
        first = "feed: 0 kB to 250 kB: 2, stopped at the limit: 0"
        assert said() == [first]
        with runs.only(db):
            assert sweep.run(db, s) is False  # another sweep is going: nothing is read
        sweep.backlog(db, s, 0)
        assert said() == [first]
        monkeypatch.setattr(collect, "MAX_BODY", len(FEED) - 1)
        sweep.run(db, s)
        assert said() == [first, "feed: 0 kB to 250 kB: 2, stopped at the limit: 1"]
    levels = {r.levelno for r in caplog.records if r.getMessage().startswith(START)}
    assert levels == {logging.INFO}
