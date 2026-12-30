"""
Async handlers that do blocking work, moved off the event loop.

The API is one process with one event loop. A plain `def` route runs in a
worker thread, but an `async def` one runs ON the loop, so every database
read, bucket upload, photo decode or call to Supabase inside it stops
everybody else's request until it returns (2026-12-30). Those handlers are
async for one reason: a form or a JSON body has to be awaited.

`off_loop` keeps the handler as written: the body is read on the loop (the
only part that waits on the client's connection; Starlette caches it on the
request), then the handler runs start to finish in a worker thread, on a
small loop of its own.

`tests/test_off_loop.py` fails a new `async def` route that is neither
wrapped nor listed there with the reason it may stay on the loop.
"""
import asyncio
import functools
from typing import Awaitable, Callable, Literal, Optional

import anyio.to_thread

OFF_LOOP = "_phantra_off_loop"


def off_loop(body: Optional[Literal["form", "json"]] = None) -> Callable:
    """`@router.post(...)` above, `@off_loop("form")` below it. `body` is
    what the handler reads off `request`, so it is read before the move."""
    def wrap(handler: Callable[..., Awaitable]) -> Callable[..., Awaitable]:
        @functools.wraps(handler)          # FastAPI reads the signature through this
        async def route(*args, **kwargs):
            request = kwargs.get("request")
            if body == "form":
                await request.form()
            elif body == "json":
                await request.body()
            return await anyio.to_thread.run_sync(
                lambda: asyncio.run(handler(*args, **kwargs)))
        setattr(route, OFF_LOOP, True)
        return route
    return wrap
