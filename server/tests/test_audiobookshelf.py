import httpx
import pytest

from app.events import EventBus
from app.services.audiobookshelf import AbsError, AbsIndex, AudiobookshelfService, author_key, norm
from tests.conftest import add_account, import_books, make_book

ITEMS = [
    {"relPath": "Tolkien/Der Hobbit [B0HOBBIT01]", "media": {"metadata": {"title": "Der Hobbit", "authorName": "J.R.R. Tolkien"}}},
    {"relPath": "x", "media": {"metadata": {"title": "Something", "authorName": "A", "asin": "b0meta0001"}}},
    {"relPath": "y", "media": {"metadata": {"title": "Die Känguru-Chroniken: Live", "authorName": "Marc-Uwe Kling"}}},
]


def abs_transport(token="tok", items=ITEMS, calls=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(request.url))
        if request.headers.get("authorization") != f"Bearer {token}":
            return httpx.Response(401)
        if request.url.path == "/api/libraries":
            return httpx.Response(200, json={"libraries": [{"id": "L1", "mediaType": "book"},
                                                           {"id": "P1", "mediaType": "podcast"}]})
        if request.url.path == "/api/libraries/L1/items":
            return httpx.Response(200, json={"results": items, "total": len(items)})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def test_norm_and_author_key():
    assert norm("Die Känguru-Chroniken: Ansichten") == "diekanguruchroniken"
    assert author_key("J. R. R. Tolkien") == author_key("J.R.R. Tolkien, Wolfgang Krege") == "tolkien"


def test_index_matching():
    idx = AbsIndex()
    for it in ITEMS:
        m = it["media"]["metadata"]
        idx.add(asin=m.get("asin"), title=m["title"], author=m["authorName"], path=it["relPath"])
    assert idx.contains("B0HOBBIT01", "anything", [])  # ASIN from libera's folder name
    assert idx.contains("B0META0001", "x", [])  # ASIN from ABS metadata, case-insensitive
    assert idx.contains("OTHER", "Die Känguru-Chroniken", ["Marc-Uwe Kling"])  # title + author
    assert not idx.contains("OTHER", "Die Känguru-Chroniken", ["Someone Else"])
    assert not idx.contains("OTHER", "Unknown", ["Marc-Uwe Kling"])


@pytest.mark.asyncio
async def test_sync_and_errors(db):
    svc = AudiobookshelfService(db, EventBus(), env={}, transport=abs_transport())
    assert svc.in_abs("B0HOBBIT01", "", []) is None and not svc.configured
    with pytest.raises(AbsError):
        await svc.sync()
    svc.configure("http://abs.local:13378/", "tok")
    status = await svc.sync()
    assert status["error"] is None and status["item_count"] == 3 and status["url"] == "http://abs.local:13378"
    assert "token" not in status and status["token_set"] is True
    assert svc.in_abs("B0HOBBIT01", "", []) is True and svc.in_abs("NOPE", "Nope", []) is False

    svc.configure(None, "wrong")
    status = await svc.sync()
    assert "token" in status["error"]
    assert svc.in_abs("B0HOBBIT01", "", []) is True  # the last good index stays

    svc.configure("", None)
    assert svc.in_abs("B0HOBBIT01", "", []) is None
    with pytest.raises(ValueError):
        svc.configure("abs.local", None)


def test_api_and_library_flag(client, db):
    add_account(db)
    import_books(db, 1, [make_book("B0HOBBIT01", title="Der Hobbit", authors=["J. R. R. Tolkien"]),
                         make_book("B0NEW00001", title="Brand new")])
    assert {b["in_abs"] for b in client.get("/api/library").json()} == {None}
    assert client.get("/api/audiobookshelf").json()["configured"] is False
    assert client.post("/api/audiobookshelf/sync").status_code == 400
    assert client.put("/api/audiobookshelf", json={"url": "nope"}).status_code == 400

    svc = client.app.state.ctx.audiobookshelf
    svc._transport = abs_transport()
    resp = client.put("/api/audiobookshelf", json={"url": "http://abs.local", "token": "tok"})
    assert resp.status_code == 200 and resp.json()["item_count"] == 3
    flags = {b["audible_id"]: b["in_abs"] for b in client.get("/api/library").json()}
    assert flags == {"B0HOBBIT01": True, "B0NEW00001": False}
    book_id = next(b["id"] for b in client.get("/api/library").json() if b["audible_id"] == "B0NEW00001")
    assert client.get(f"/api/library/{book_id}").json()["in_abs"] is False
