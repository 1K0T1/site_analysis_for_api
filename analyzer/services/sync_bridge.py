import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

from django.db import close_old_connections, connections

T = TypeVar("T")


def has_running_event_loop() -> bool:
    # Check if an asyncio event loop is running in the current thread
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def run_in_clean_sync_thread(func: Callable[..., T], /, *args, **kwargs) -> T:
    # Run sync call (Django ORM or async_to_sync) in a clean worker thread
    if not has_running_event_loop():
        return func(*args, **kwargs)

    def _worker() -> T:
        close_old_connections()
        try:
            return func(*args, **kwargs)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="sync_bridge") as executor:
        return executor.submit(_worker).result()
