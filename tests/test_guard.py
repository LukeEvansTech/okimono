"""Who may reach the pages: known host names only, and a write only from our own pages or a
client that sends no browser headers (the phone, curl). Every name here is made up."""

import logging
import os
import time

import pytest
from fastapi.testclient import TestClient
from okimono import collection, config, profile, sweep
from okimono.db import open_db
from okimono.web import create_app

HOST = "okimono.example.test"
OURS = f"https://{HOST}"
LIKES = {
    "franchises": {"Sky Pirates": 1},
    "studios": {},
    "aliases": {},
    "characters": {"Sky Pirates": ["Captain Wren"]},
    "never": ["Grim Baron"],
    "notes": ["Big bases are fine."],
}
PIECE = [{"id": "P001", "item": "Captain Wren 1/6 statue", "state": "received"}]
CROSS = [
    {"origin": "https://elsewhere.example"},
    {"sec-fetch-site": "cross-site"},
    {"origin": "null"},
]
# One of each kind of write: a page form, an upload, a page button, the phone's JSON.
WRITES = [
    ("POST", "/profile", {"data": {"seen": "x", "never": "Somebody"}}),
    ("POST", "/import", {"data": {"kind": "collection"}, "files": {"file": ("c.json", "[]")}}),
    ("POST", "/item/P001/photo", {"files": {"file": ("p.jpg", b"not an image")}}),
    ("POST", "/runs/now", {}),
    ("PUT", "/api/v1/likes", {"json": {"seen": "x", "never": "Somebody"}}),
    ("POST", "/api/v1/sweep", {}),
    ("POST", "/api/v1/listings/1/restore", {}),
]


def build(tmp_path, monkeypatch, **env):
    """The app with only the given settings: nothing inherited from the shell running the tests."""
    for name in list(os.environ):
        if name.startswith("OKIMONO_") or name in ("APP_VERSION", "APPRISE_URLS"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OKIMONO_DATA", str(tmp_path))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    s = config.load()
    db = open_db(s.common.db_path)
    profile.save(db, LIKES)
    collection.replace(db, PIECE)
    started: list[str] = []
    monkeypatch.setattr(sweep, "run", lambda *a: started.append(a[2]) or 1)
    return create_app(s, db), db, started


@pytest.fixture
def guarded(tmp_path, monkeypatch):
    return build(
        tmp_path, monkeypatch, OKIMONO_PUBLIC_URL=OURS, OKIMONO_ALLOWED_HOSTS="okimono.internal"
    )


def test_an_unknown_host_is_refused_once_hosts_are_configured(guarded):
    app, _, _ = guarded
    assert TestClient(app, base_url="http://elsewhere.example").get("/").status_code == 400
    assert TestClient(app, base_url=OURS).get("/").status_code == 200
    assert TestClient(app, base_url="http://okimono.internal:8080").get("/").status_code == 200
    assert TestClient(app, base_url="http://localhost:8080").get("/").status_code == 200


def test_probes_and_the_scrape_answer_under_any_host(guarded):
    client = TestClient(guarded[0], base_url="http://10.0.0.9:8080")
    assert client.get("/health").status_code == 200
    assert client.get("/metrics").status_code == 200
    assert client.get("/new").status_code == 400


def test_with_no_hosts_configured_any_host_is_answered_and_a_warning_says_so(
    tmp_path, monkeypatch, caplog
):
    with caplog.at_level(logging.WARNING):
        app, _, _ = build(tmp_path, monkeypatch)
    assert "OKIMONO_ALLOWED_HOSTS" in caplog.text
    assert TestClient(app, base_url="http://anything.example").get("/").status_code == 200


@pytest.mark.parametrize("headers", CROSS)
@pytest.mark.parametrize("method,path,kw", WRITES)
def test_a_write_another_site_sent_is_refused_and_changes_nothing(
    guarded, method, path, kw, headers
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    app, db, started = guarded
    likes, pieces = profile.load(db), collection.find(db)
    client = TestClient(app, base_url=OURS)
    got = client.request(method, path, headers=headers, follow_redirects=False, **kw)
    assert got.status_code == 403
    assert profile.load(db) == likes and collection.find(db) == pieces and started == []


def test_a_write_from_our_own_page_is_accepted(guarded):
    app, db, started = guarded
    client = TestClient(app, base_url=OURS)
    ours = {"origin": OURS, "sec-fetch-site": "same-origin"}
    form = {"seen": profile.current(db), "chars:Sky Pirates": "Captain Wren", "never": "Nobody"}
    saved = client.post("/profile", data=form, headers=ours, follow_redirects=False)
    assert saved.headers["location"] == "/profile?saved=1"
    assert profile.load(db)["never"] == ["Nobody"]
    assert client.post("/runs/now", headers=ours, follow_redirects=False).status_code == 303
    _wait(started)
    assert started == ["manual"]


def test_a_write_with_no_browser_headers_is_accepted(guarded):
    """The phone app and curl send no Origin and no Sec-Fetch headers."""
    app, db, started = guarded
    client = TestClient(app, base_url=OURS)
    seen = client.get("/api/v1/likes").json()["version"]
    body = {"seen": seen, "characters": [{"name": "Sky Pirates", "text": "Gull"}], "never": ""}
    assert client.put("/api/v1/likes", json=body | {"notes": ""}).status_code == 200
    assert profile.load(db)["characters"] == {"Sky Pirates": ["Gull"]}
    assert client.post("/api/v1/sweep").status_code == 202
    _wait(started)
    assert started == ["manual"]


def _wait(started):
    for _ in range(50):  # the sweep starts on its own thread
        if started:
            return
        time.sleep(0.02)
