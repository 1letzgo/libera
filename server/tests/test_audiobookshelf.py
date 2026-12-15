import httpx
import pytest

from app.events import EventBus
from app.services.audiobookshelf import AbsError, AbsIndex, AudiobookshelfService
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


def test_index_matching():
    idx = AbsIndex()
    for it in ITEMS:
        m = it["media"]["metadata"]
        idx.add(asin=m.get("asin"), path=it["relPath"])
    assert idx.contains("B0HOBBIT01")  # ASIN from libera's folder name
    assert idx.contains("b0meta0001")  # ASIN from ABS metadata, case-insensitive
    assert not idx.contains("B0KANGURU1")  # same title in ABS but no ASIN: no match by title
    assert not idx.contains(None)


@pytest.mark.asyncio
async def test_sync_and_errors(db):
    svc = AudiobookshelfService(db, EventBus(), env={}, transport=abs_transport())
    assert svc.in_abs("B0HOBBIT01") is None and not svc.configured
    with pytest.raises(AbsError):
        await svc.sync()
    svc.configure("http://abs.local:13378/", "tok")
    status = await svc.sync()
    assert status["error"] is None and status["item_count"] == 3 and status["url"] == "http://abs.local:13378"
    assert "token" not in status and status["token_set"] is True
    assert svc.in_abs("B0HOBBIT01") is True and svc.in_abs("NOPE") is False

    svc.configure(None, "wrong")
    status = await svc.sync()
    assert "token" in status["error"]
    assert svc.in_abs("B0HOBBIT01") is True  # the last good index stays

    svc.configure("", None)
    assert svc.in_abs("B0HOBBIT01") is None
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


@pytest.mark.asyncio
async def test_finished_download_triggers_rescan(db, monkeypatch):
    """A download reported "done" on the event bus makes the service scan and re-read soon after."""
    import asyncio

    import httpx

    from app.events import EventBus
    from app.services import audiobookshelf as absmod

    calls: list[str] = []
    asins = {"value": []}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/libraries":
            return httpx.Response(200, json={"libraries": [{"id": "lib1", "mediaType": "book"}]})
        if request.url.path.endswith("/scan"):
            return httpx.Response(200)
        items = [{"media": {"metadata": {"asin": a}}} for a in asins["value"]]
        return httpx.Response(200, json={"results": items, "total": len(items)})

    monkeypatch.setattr(absmod, "AFTER_DOWNLOAD_S", (0,))

    events = EventBus()
    events.attach(asyncio.get_running_loop())
    svc = absmod.AudiobookshelfService(db, events, env={"ABS_URL": "http://abs", "ABS_TOKEN": "t"},
                                       transport=httpx.MockTransport(handler))
    await svc.sync()
    assert svc.in_abs("B0TESTTEST") is False

    svc._watch_task = asyncio.get_running_loop().create_task(svc._watch_downloads())
    await asyncio.sleep(0)
    asins["value"] = ["B0TESTTEST"]
    events.publish("download.updated", "d1", {"status": "done"})
    for _ in range(50):
        await asyncio.sleep(0.01)
        if svc.in_abs("B0TESTTEST"):
            break
    await svc.stop()
    assert svc.in_abs("B0TESTTEST") is True
    assert "POST /api/libraries/lib1/scan" in calls
