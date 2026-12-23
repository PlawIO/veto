"""Runs Veto's checks from code that can't await them."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional, TypeVar

T = TypeVar("T")

_starting = threading.Lock()
_loop: Optional[asyncio.AbstractEventLoop] = None
_thread: Optional[threading.Thread] = None


def _get_loop() -> asyncio.AbstractEventLoop:
    """Return the one event loop that all blocking checks share.

    A loop for each check would close its connections to a server every time, and
    cancel the logging that a check leaves running.
    """
    global _loop, _thread
    with _starting:
        if _loop is None or _thread is None or not _thread.is_alive():
            _loop = asyncio.new_event_loop()
            _thread = threading.Thread(target=_loop.run_forever, name="veto-checks", daemon=True)
            _thread.start()
        return _loop


def run_blocking(coroutine: Coroutine[Any, Any, T]) -> T:
    """Wait for ``coroutine`` in a plain function, even while an event loop is running."""
    if threading.current_thread() is _thread:
        # The shared loop is waiting for this call, so it can't run it.
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coroutine).result()
    return asyncio.run_coroutine_threadsafe(coroutine, _get_loop()).result()
