"""How much of a photo upload from the phone is read before it is refused. The limits are made
tiny and the bodies are invented; nothing large is ever built."""

import asyncio
import base64
import io
import json

import pytest
from fastapi.testclient import TestClient
from okimono import collection, config, phone
from okimono.db import open_db
from okimono.web import create_app
from PIL import Image

PIECE = "/api/v1/collection/P003"
PHOTO = f"{PIECE}/photo"
TOO_LARGE = (413, {"error": "That photo is too large."})


@pytest.fixture(name="client")
def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("OKIMONO_DATA", str(tmp_path))
    s = config.load()
    db = open_db(s.common.db_path)
    collection.replace(db, [{"id": "P003", "item": "Moon Knight bust", "state": "received"}])
    return TestClient(create_app(s, db))


def send_raw(client, chunks, **headers):
    """Post a body to the app piece by piece, with no server or client library in between.
    Returns the status, the answer and how many pieces the app asked for."""
    sent, asked = [], 0
    names = {"host": "testserver", "content_type": "application/json", **headers}
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": PHOTO,
        "raw_path": PHOTO.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(k.replace("_", "-").encode(), v.encode()) for k, v in names.items()],
        "server": ("testserver", 80),
        "client": ("testclient", 1),
    }
    left = list(chunks)

    async def receive():
        nonlocal asked
        asked += 1
        if not left:
            return {"type": "http.disconnect"}
        chunk = left.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": chunk != b""}

    async def send(message):
        sent.append(message)

    asyncio.run(client.app(scope, receive, send))
    body = b"".join(m.get("body", b"") for m in sent)
    return sent[0]["status"], json.loads(body), asked


def test_a_photo_upload_over_the_limit_is_refused_before_it_is_read_whole(client, monkeypatch):
    monkeypatch.setattr(collection, "PHOTO_UPLOAD", 3)
    room = phone.photo_room(3)
    chunks = [b" " * 100] * (room // 100 + 50) + [b""]
    # A declared length over the limit: nothing is read.
    assert send_raw(client, chunks, content_length=str(room + 1)) == (*TOO_LARGE, 0)
    # No length, or one that says too little: reading stops with the piece that passes the limit.
    for headers in ({}, {"content_length": "10"}, {"transfer_encoding": "chunked"}):
        assert send_raw(client, chunks, **headers) == (*TOO_LARGE, room // 100 + 1), headers
    assert client.get(PIECE).json()["photo"] is None


def test_a_photo_at_the_limit_is_taken_however_its_base64_is_written(client, monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (40, 50), "red").save(buf, "JPEG")
    raw = buf.getvalue()
    monkeypatch.setattr(collection, "PHOTO_UPLOAD", len(raw))
    text = json.dumps({"photo": base64.b64encode(raw).decode()}).replace("/", "\\/").encode()
    chunks = [text[i : i + 100] for i in range(0, len(text), 100)] + [b""]
    status, answer, _ = send_raw(client, chunks)
    assert status == 200 and client.get(answer["photo"]).status_code == 200
    # Every character a "/", which the phone's JSON writes as two: the longest body a photo makes.
    # It is read and decoded, and then refused for what it is.
    monkeypatch.setattr(collection, "PHOTO_UPLOAD", 3000)
    for size, status in ((3000, 422), (3003, 413)):
        text = b'{"photo": "' + b"\\/" * (size // 3 * 4) + b'"}'
        assert len(text) <= phone.photo_room(3000)
        assert send_raw(client, [text, b""], content_length=str(len(text)))[0] == status, size


def test_the_upload_limit_leaves_the_other_refusals_as_they_were(client):
    unread = (422, {"error": "The request could not be read."})
    for body in (b"{", b"[]", b"{}", b'{"photo": 1}', b""):
        assert send_raw(client, [body, b""] if body else [b""])[:2] == unread, body
    good = b'{"photo": "bm8="}'
    assert send_raw(client, [good, b""], content_type="text/plain")[:2] == unread
    assert send_raw(client, [good, b""], sec_fetch_site="cross-site")[0] == 403
    # The phone went away part way through: a refusal, not a crash.
    assert send_raw(client, [good[:5]])[:2] == (
        400,
        {"error": "There was an error parsing the body."},
    )
