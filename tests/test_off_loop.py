"""Blocking work never runs on the event loop (app/off_loop.py, 2026-12-30)."""
import asyncio
import inspect
import threading
import time

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.routing import APIRoute

from app.main import app
from app.off_loop import OFF_LOOP, off_loop

# `async def` routes that may stay on the loop, and why. Anything new
# belongs behind off_loop, or is a plain `def`.
STAYS = {
    # the stream itself: it only waits on a queue
    "jobs_stream",
    # one short write each to the open chat, whose order matters: a late
    # "new session" must not land before the save it follows
    "assistant_persona", "assistant_project_save", "assistant_project_clear",
    "assistant_chat_open", "assistant_chat_delete", "assistant_project_new",
    "assistant_reference_verdicts",
    # money: deliveries are handled one at a time today, and moving that is
    # its own change with its own tests
    "stripe_webhook",
    # a few short reads; the slow part (the tool, the save) is in a thread
    "me", "tool", "upload", "upload_post",
}


def _routes(routes):
    """Every route, included routers' too: FastAPI keeps those nested, so a
    flat pass over app.routes sees 15 of the 300-odd."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield r
        elif getattr(r, "original_router", None) is not None:
            yield from _routes(r.original_router.routes)


def test_every_async_route_is_off_the_loop_or_says_why():
    loose = {r.endpoint.__name__ for r in _routes(app.routes)
             if inspect.iscoroutinefunction(inspect.unwrap(r.endpoint))
             and not getattr(r.endpoint, OFF_LOOP, False)
             and r.endpoint.__module__ != "app.main"}       # the dev console's own forms
    assert loose - STAYS == set(), (
        "async routes doing their work on the event loop: put @off_loop(...) under the "
        "router decorator, or make it a plain def")


def test_the_list_of_exceptions_is_not_stale():
    names = {r.endpoint.__name__ for r in _routes(app.routes)}
    assert len(names) > 200                   # the walk still reaches the routers
    assert STAYS - names == set()


def _slow_app():
    small = FastAPI()
    seen = {}

    @small.post("/slow")
    @off_loop("form")
    async def slow(request: Request, who: str = Depends(lambda: "mike")):
        form = await request.form()
        seen["thread"] = threading.get_ident()
        time.sleep(0.5)                       # a database read, a bucket upload
        body = await form["file"].read()
        return {"who": who, "bytes": len(body), "note": form["note"]}

    @small.get("/quick")
    async def quick():
        return {"ok": True}

    return small, seen


def test_a_slow_handler_does_not_hold_up_the_others():
    small, seen = _slow_app()

    async def go():
        transport = httpx.ASGITransport(app=small)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            started = time.perf_counter()
            slow = [asyncio.create_task(c.post("/slow", data={"note": "hi"},
                                               files={"file": ("a.bin", b"x" * 10)}))
                    for _ in range(3)]
            await asyncio.sleep(0.1)          # all three are inside their sleep
            before = time.perf_counter()
            assert (await c.get("/quick")).status_code == 200
            waited = time.perf_counter() - before
            answers = [await t for t in slow]
            return waited, time.perf_counter() - started, answers

    waited, total, answers = asyncio.run(go())
    assert waited < 0.3                       # it was the rest of 1.5s on the loop
    assert total < 1.2
    assert [a.json() for a in answers] == [{"who": "mike", "bytes": 10, "note": "hi"}] * 3
    assert seen["thread"] != threading.get_ident()


def test_a_big_upload_spooled_to_disk_is_still_read():
    small, _ = _slow_app()

    async def go():
        transport = httpx.ASGITransport(app=small)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.post("/slow", data={"note": "big"},
                                files={"file": ("a.bin", b"x" * (3 << 20))})

    assert asyncio.run(go()).json()["bytes"] == 3 << 20
