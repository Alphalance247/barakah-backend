"""
Bounded in-process job queues.

A fixed number of daemon workers per pool, so a burst of submissions queues up
instead of starting one thread (and one ffmpeg) each. Jobs are not persisted:
`apps.moderation.recovery` re-queues interrupted media work at startup.
"""
import logging
import queue
import threading
from typing import Callable

from django.conf import settings
from django.db import close_old_connections, connections

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_QUEUES: dict[str, queue.Queue] = {}


def _pool_size(pool: str) -> int:
    if pool == "media":
        return max(1, int(getattr(settings, "BARAKAH_MEDIA_WORKERS", 2)))
    return 4


def _work(jobs: queue.Queue) -> None:
    while True:
        fn, args = jobs.get()
        close_old_connections()
        try:
            fn(*args)
        except Exception:
            logger.exception("Background job %s failed", getattr(fn, "__name__", fn))
        finally:
            connections.close_all()
            jobs.task_done()


def submit(pool: str, fn: Callable, *args) -> None:
    """Queues `fn(*args)` on the named pool, starting its workers on first use."""
    with _LOCK:
        jobs = _QUEUES.get(pool)
        if jobs is None:
            jobs = _QUEUES[pool] = queue.Queue()
            for index in range(_pool_size(pool)):
                threading.Thread(
                    target=_work,
                    args=(jobs,),
                    name=f"barakah-{pool}-{index}",
                    daemon=True,
                ).start()
    jobs.put((fn, args))
