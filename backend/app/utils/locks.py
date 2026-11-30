"""A cross-process lock with a time limit, in Redis (SET NX PX).

Used so only one process works on a given background task at a time (e.g.
pre-summarizing a live recording), across all web and worker processes. The
lock expires on its own, so a crashed holder never blocks anyone for long,
and only the holder can release it.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from backend.app.database.redis_store import key, r

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


def try_acquire(name: str, ttl_seconds: float) -> str | None:
    """Take the lock if it's free or expired. Returns a holder id, or None."""
    holder = uuid.uuid4().hex
    if r().set(key("lock", name), holder, nx=True, px=max(int(ttl_seconds * 1000), 1)):
        return holder
    return None


def release(name: str, holder: str) -> None:
    r().eval(_RELEASE, 1, key("lock", name), holder)


@contextmanager
def held(name: str, ttl_seconds: float) -> Iterator[bool]:
    """`with held("x", 60) as got:` — got is False if someone else holds it."""
    holder = try_acquire(name, ttl_seconds)
    try:
        yield holder is not None
    finally:
        if holder is not None:
            release(name, holder)
