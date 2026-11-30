"""Redis client and key naming.

Every key is `<REDIS_PREFIX>:<parts...>`, so several deployments or test runs
can share one Redis without seeing each other's data.
"""

import threading

import redis

from backend.app.core import config

_clients: dict[str, redis.Redis] = {}
_lock = threading.Lock()


def r() -> redis.Redis:
    url = config.REDIS_URL
    with _lock:
        if url not in _clients:
            _clients[url] = redis.Redis.from_url(
                url, decode_responses=True, socket_timeout=10, health_check_interval=30
            )
        return _clients[url]


def key(*parts) -> str:
    return ":".join([config.REDIS_PREFIX, *(str(p) for p in parts)])


def ping() -> bool:
    try:
        return bool(r().ping())
    except Exception:
        return False
